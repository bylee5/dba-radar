"""알림 (Slack 웹훅).

두 가지 판정을 따로 돌린다.
  - 수집이 한 번 끝날 때마다 run()        : 변경 · 데이터 복제 · 점검 · 조회 실패 (alerts.py)
  - 지표 점검 주기마다 run_metrics()     : CPU · 메모리 · 디스크 · IOPS · 네트워크 임계값 (metrics.py, CloudWatch)
두 판정 모두 반복을 걸러(dedup) 경로(Slack 웹훅 · 채널)별로 보낸다(slack).

config.yaml 예시 (사이트의 [알림 설정] 화면에서 바꾸면 data/notify-settings.json 에 저장되고 이 값이 우선)
  notify:
    base_url: https://dbaradar.example.com   # 메시지 속 링크 (없으면 링크 없이 글자만)
    repeat_hours: 24                          # 계속되는 문제는 24시간마다 다시 (0: 다시 안 보냄, 0.25 = 15분)
    resolved: true                            # 문제가 사라지면 '해소' 한 번 알림
    quiet_hours: "23:00-08:00"                # (선택) 이 시간에는 보내지 않고 끝난 뒤 모아서
    max_items: 20                             # 메시지 하나에 넣을 최대 건수 (나머지는 '외 N건')
    metric_interval_minutes: 10               # 지표 임계값 점검 주기
    rules: [...]                              # 지표 임계값 규칙 (없으면 metrics.DEFAULT_RULES)
    slack:
      - name: dba                             # 경로 이름 (상태 파일 data/notify-dba.json)
        webhook_env: SLACK_WEBHOOK_URL        # 웹훅 주소가 들어 있는 환경변수 이름 (주소는 설정 파일에 넣지 않음)
        channel: "#dba-alert"                 # (선택) 채널 지정 — 웹훅 종류에 따라 무시될 수 있음
        events: [changes, replication, checks, collect_errors, metrics]
        min_severity: warn                    # info | warn | bad
        accounts: ["*"]                       # 계정 이름 패턴

테스트 메시지:  python -m dbaradar.notify --test [--config config.yaml]
"""
from __future__ import annotations

import fnmatch
import os
import re
import threading
import time
from datetime import datetime, timezone

from . import alerts as alerts_mod
from . import config as config_mod
from . import logs_attach
from . import metrics as metrics_mod
from . import policy as policy_mod
from . import slack
from .dedup import DedupStore, in_quiet

DEFAULT_WEBHOOK_ENV = "SLACK_WEBHOOK_URL"
MAIN, METRICS = "main", "metrics"   # 판정 범위


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name or "default")[:60]


class Route:
    """알림을 보낼 곳 하나 (Slack 웹훅 하나 + 선택 채널)."""

    def __init__(self, conf: dict, defaults: dict, data_dir: str):
        self.name = conf.get("name") or "default"
        self.webhook_env = conf.get("webhook_env") or DEFAULT_WEBHOOK_ENV
        self.channel = (conf.get("channel") or "").strip()
        self.events = tuple(e for e in (conf.get("events") or alerts_mod.EVENTS) if e in alerts_mod.EVENTS)
        self.min_rank = alerts_mod.SEVERITY_RANK.get(conf.get("min_severity") or defaults.get("min_severity") or "warn", 1)
        self.accounts = conf.get("accounts") or ["*"]
        self.enabled = conf.get("enabled", True) is not False   # 사이트에서 '일시 중지' 가능
        pick = lambda k, d: conf[k] if k in conf else defaults.get(k, d)  # noqa: E731
        self.repeat_hours = float(pick("repeat_hours", 24))
        self.resolved = bool(pick("resolved", True))
        self.quiet_hours = pick("quiet_hours", None)
        self.max_items = int(pick("max_items", 20))
        self.store = DedupStore(os.path.join(data_dir, f"notify-{_safe_name(self.name)}.json"))
        self.status: dict = {}

    @property
    def webhook(self) -> str:
        return os.environ.get(self.webhook_env, "")

    @property
    def webhook_set(self) -> bool:
        return bool(self.webhook)

    def main_events(self) -> tuple:
        return tuple(e for e in self.events if e in alerts_mod.MAIN_EVENTS)

    def records(self) -> list[dict]:
        """반복 방지 기록 중 진행 중인 문제 (화면 표시용, 심각한 것 · 오래된 것 먼저)."""
        out = [{"key": k, **v, "muted": self.store.muted(k)} for k, v in self.store.data.get("alerts", {}).items()
               if v.get("state") != "once"]
        order = {"bad": 0, "warn": 1, "info": 2}
        return sorted(out, key=lambda r: (order.get(r.get("severity"), 9), r.get("first", 0)))

    def wants(self, a: dict) -> bool:
        return (a["event"] in self.events and alerts_mod.SEVERITY_RANK.get(a["severity"], 0) >= self.min_rank
                and any(fnmatch.fnmatchcase(a.get("account") or "", str(p)) for p in self.accounts))


class Notifier:
    def __init__(self, settings: dict, data_dir: str = "data", site_name: str | None = None, sender=None, clock=time.time,
                 log_fetch=None):
        self.data_dir = data_dir
        self._log_fetch = log_fetch  # 테스트용 (기본: dbaradar.aws.fetch_log_events)
        self.config_notify = settings.get("notify") or {}
        self.site = site_name or settings.get("site_name") or "DBA Radar"
        self.tz = float(settings.get("display_utc_offset_hours", 9))
        self.sender = sender or slack.send
        self.clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.base_settings = settings
        self.metric_status: dict = {}
        conf, self.source = config_mod.load(self.config_notify, data_dir)
        self._apply(conf)

    # ------------------------------------------------------------------ 설정
    def _apply(self, conf: dict):
        self.conf = conf
        self.settings = {**self.base_settings, "notify": conf}
        self.base_url = (conf.get("base_url") or "").strip()
        self.all_routes = [Route(r, conf, self.data_dir) for r in (conf.get("slack") or []) if isinstance(r, dict)]
        self.routes = [r for r in self.all_routes if r.enabled]
        rules = conf.get("rules")
        self.rules = [dict(r) for r in (metrics_mod.DEFAULT_RULES if rules is None else rules)]
        self.metric_interval = max(1, int(conf.get("metric_interval_minutes") or 10))
        self.metric_logs = logs_attach.conf_of(conf)

    def reconfigure(self, conf: dict, by: str = ""):
        """사이트에서 저장: 파일에 기록하고 즉시 반영 (반복 방지 기록 · 음소거는 경로 이름별로 유지)."""
        with self._lock:
            config_mod.save(conf, self.data_dir, by)
            self.source = "site"
            self._apply({**config_mod.DEFAULTS, **conf})
        self._wake.set()  # 지표 점검 주기가 바뀌었을 수 있음

    def revert_to_config(self):
        """사이트 설정 삭제 → config.yaml 의 notify: 로 돌아감."""
        with self._lock:
            config_mod.remove(self.data_dir)
            conf, self.source = config_mod.load(self.config_notify, self.data_dir)
            self._apply(conf)
        self._wake.set()

    def route(self, name: str) -> Route | None:
        return next((r for r in self.all_routes if r.name == name), None)

    def reset(self, name: str) -> bool:
        """반복 방지 기록 초기화 (음소거는 유지) → 다음 판정 때 현재 문제를 기준점으로 다시 기록하고 시작 안내."""
        r = self.route(name)
        if not r:
            return False
        with self._lock:
            r.store.data = {"alerts": {}, "meta": {}, "mutes": r.store.data.get("mutes", {})}
            r.store.save()
        return True

    # ------------------------------------------------------------------ 음소거
    def mute(self, route: str, key: str, hours, title: str = "", by: str = "") -> bool:
        r = self.route(route)
        if not r:
            return False
        r.store.mute(key, hours, title, by, self.clock())
        return True

    def unmute(self, route: str, key: str) -> bool:
        r = self.route(route)
        if not r:
            return False
        r.store.unmute(key)
        return True

    def mute_server(self, route: str, pid: str, server: str, hours, label: str = "", by: str = "") -> int:
        """'알림 × 서버' 음소거 — route 가 '*' 이면 모든 경로. 반환: 적용한 경로 수."""
        targets = self.all_routes if route == "*" else [r for r in self.all_routes if r.name == route]
        key = DedupStore.server_key(pid, server)
        for r in targets:
            r.store.mute(key, hours, label, by, self.clock())
        return len(targets)

    def unmute_server(self, route: str, pid: str, server: str) -> int:
        targets = self.all_routes if route == "*" else [r for r in self.all_routes if r.name == route]
        for r in targets:
            r.store.unmute(DedupStore.server_key(pid, server))
        return len(targets)

    def server_mutes(self, pid: str) -> list[dict]:
        """이 알림에서 음소거한 서버 (경로 중 하나라도) — [{server, label, until, routes}]."""
        out: dict = {}
        prefix = pid + "@"
        for r in self.all_routes:
            for m in r.store.mutes(self.clock()):
                if m["key"].startswith(prefix):
                    s = m["key"][len(prefix):]
                    e = out.setdefault(s, {"server": s, "label": m.get("title") or s, "until": m["until"], "routes": []})
                    e["routes"].append(r.name)
        return sorted(out.values(), key=lambda x: x["label"])

    def alert_name(self, pid: str) -> str:
        kind, _, ident = pid.partition(":")
        if kind == "rule":
            return next((r.get("name") or ident for r in self.rules if r.get("id") == ident), ident)
        return config_mod.EVENT_TEXT.get(ident, ident).split(" (")[0]

    def server_options(self, pid: str, snap: dict) -> list[tuple[str, str]]:
        """이 알림을 서버별로 음소거할 때 고를 수 있는 서버 (DB · 복제 작업 · 계정)."""
        kind, _, ident = pid.partition(":")
        dbs = snap.get("dbs") or []
        if kind == "rule":
            rule = next((r for r in self.rules if r.get("id") == ident), None)
            if not rule:
                return []
            return [(d["key"], f'{d.get("label") or d["id"]} ({d["account"]})')
                    for d in metrics_mod.targets(dbs) if metrics_mod.applies({**rule, "enabled": True}, d)]
        if ident in ("checks", "changes"):
            return [(d["key"], f'{d.get("label") or d["id"]} ({d["kind"]} · {d["account"]})')
                    for d in dbs if d.get("role") == "cluster" or not d.get("cluster_id")]
        if ident == "replication":
            out = [(f'dms:{t["account"]}:{t["region"]}:{t["id"]}', f'DMS {t["id"]} ({t["account"]})')
                   for t in snap.get("dms") or [] if t.get("kind") in ("task", "serverless")]
            out += [(f'dts:{j["account"]}:{j["region"]}:{j["id"]}', f'DTS {j.get("name") or j["id"]} ({j["account"]})')
                    for j in snap.get("dts") or []]
            return out
        if ident == "collect_errors":
            return [(f"acct:{a}", f"계정 {a}") for a in sorted({d["account"] for d in dbs} | {e["account"] for e in snap.get("errors") or []})]
        return []

    def mute_route(self, route: str, hours, by: str = "") -> bool:
        r = self.route(route)
        if not r:
            return False
        r.store.mute_route(hours, by, self.clock()) if hours else r.store.unmute_route()
        return True

    # ------------------------------------------------------------------ 상태
    @property
    def enabled(self) -> bool:
        return bool(self.routes)

    @property
    def metrics_enabled(self) -> bool:
        return any(r.get("enabled", True) for r in self.rules) and any("metrics" in r.events for r in self.routes)

    def metric_plan(self, dbs: list[dict]) -> dict:
        """화면 표시용: 점검할 (DB, 지표) 수 · 1회 조회 지표 수 · 월 예상 비용."""
        pairs = metrics_mod.plan_queries([r for r in self.rules if r.get("enabled", True)], dbs)
        n = metrics_mod.query_count(pairs)
        return {"dbs": len({d["key"] for d, _ in pairs}), "pairs": len(pairs), "queries": n, "active": self.metrics_enabled,
                "monthly_usd": metrics_mod.monthly_cost(n, self.metric_interval)}

    def status(self, snap: dict, history=None) -> list[dict]:
        """알림(종류 · 지표 규칙)별 현재 상태: ok(정상) · problem(문제 N건) · off(꺼짐) · pending(점검 전).
        변경 이력은 '문제' 가 아니라 최근 24시간 건수만 (info)."""
        routes_for = lambda ev: [r for r in self.routes if ev in r.events]  # noqa: E731
        rows = []
        main = alerts_mod.build(snap, self.settings, [], ("replication", "checks", "collect_errors"))
        for ev in alerts_mod.MAIN_EVENTS:
            pid = f"event:{ev}"
            row = {"pid": pid, "kind": "event", "event": ev, "name": config_mod.EVENT_TEXT.get(ev, ev).split(" (")[0],
                   "routes": [r.name for r in routes_for(ev)], "items": []}
            if ev == "changes":
                n = len(history.changes(days=1)) if history is not None else 0
                row.update(state="info", count=n, note=f"최근 24시간 변경 {n}건")
            else:
                items = [a for a in main if a["event"] == ev]
                row.update(state="problem" if items else "ok", count=len(items), items=items)
            if not row["routes"]:
                row["off_note"] = "받는 경로 없음"
            rows.append(row)
        met_at = self.metric_status.get("at")
        met = self.metric_status.get("alerts") or []
        for rule in self.rules:
            pid = f'rule:{rule["id"]}'
            items = [a for a in met if a.get("policy") == pid]
            row = {"pid": pid, "kind": "rule", "name": rule.get("name") or rule["id"], "rule": rule,
                   "routes": [r.name for r in routes_for("metrics")], "items": items, "count": len(items)}
            if not rule.get("enabled", True):
                row["state"] = "off"
            elif not met_at or not self.metrics_enabled:
                row["state"] = "pending" if self.metrics_enabled else "off"
                row["note"] = "아직 점검 전" if self.metrics_enabled else "받는 경로 없음"
            else:
                row["state"] = "problem" if items else "ok"
            rows.append(row)
        for row in rows:  # 심각도별 건수 · 음소거 중인 건수 (경로 하나라도) · 서버별 음소거
            row["by_sev"] = {s: sum(1 for a in row["items"] if a.get("severity") == s) for s in ("bad", "warn", "info")}
            for a in row["items"]:
                a["muted"] = any(r.store.muted(a["key"], self.clock(), a) for r in self.all_routes)
            row["muted"] = sum(1 for a in row["items"] if a["muted"])
            row["server_mutes"] = self.server_mutes(row["pid"])
        return rows

    def preview(self, snap: dict, history=None) -> list[dict]:
        """지금 수집 결과로 계산했을 때 경로별로 보낼 알림 (보내지도 기록하지도 않음). 지표는 마지막 점검 결과."""
        out = []
        met = self.metric_status.get("alerts") or []
        for r in self.all_routes:
            last_id = int(r.store.meta("last_change_id") or 0)
            new_changes = history.changes_after(last_id) if (history is not None and "changes" in r.events and r.store.initialized) else []
            al = [a for a in alerts_mod.build(snap, self.settings, new_changes, r.main_events()) if r.wants(a)]
            al += [a for a in met if r.wants(a)]
            if not r.store.initialized:
                out.append({"route": r.name, "baseline": True, "active": [a for a in al if a["state"] != "once"],
                            "send": [], "gone": []})
                continue
            held: set = set()
            send, gone = r.store.plan(al, r.repeat_hours, r.resolved, self.clock(),
                                      events=set(r.main_events()) | ({"metrics"} if self.metric_status.get("at") else set()),
                                      policy=lambda x, r=r: self.policy_for(r, x), quiet=self._quiet_fn(None), held=held)
            out.append({"route": r.name, "baseline": False, "active": al, "send": send, "gone": gone,
                        "held": len(held), "muted": r.store.route_muted(self.clock())})
        return out

    # ------------------------------------------------------------------ 수집 후 판정
    def run(self, snap: dict, history=None, now_dt: datetime | None = None) -> list[dict]:
        """한 번 실행. 반환: 경로별 결과 [{route, sent, resolved, skipped, error}] (화면 · 테스트용)."""
        results = []
        with self._lock:  # 수집이 겹쳐도 같은 알림을 두 번 보내지 않도록
            for r in self.routes:
                if not r.main_events():
                    continue
                try:
                    results.append(self._run_route(r, snap, history, now_dt))
                except Exception as e:  # noqa: BLE001 - 알림 실패가 수집을 막지 않도록
                    r.status = {"at": self.clock(), "error": f"{type(e).__name__}: {e}"[:200]}
                    results.append({"route": r.name, "error": r.status["error"]})
        return results

    def _run_route(self, r: Route, snap: dict, history, now_dt) -> dict:
        now = self.clock()
        events = r.main_events()
        last_id = int(r.store.meta("last_change_id") or 0)
        new_changes = history.changes_after(last_id) if (history is not None and "changes" in events) else []
        all_alerts = [a for a in alerts_mod.build(snap, self.settings, new_changes, events) if r.wants(a)]
        max_id = max([c["id"] for c in new_changes], default=last_id)

        if not r.store.initialized:  # 처음 켰을 때: 지금 있는 문제는 기록만 하고 시작 안내 한 번
            r.store.baseline([a for a in all_alerts if a["state"] != "once"], now, MAIN)
            r.store.set_meta("last_change_id", history.max_change_id() if history is not None else 0)
            r.store.save()
            active = sum(1 for a in all_alerts if a["state"] != "once")
            msg = {"text": f"{self.site} Slack 알림을 시작합니다. 현재 확인이 필요한 항목 {active}건 — "
                           f"앞으로 새로 생기거나 상태가 바뀐 것만 알립니다."}
            err = self._send(r, self._with_channel(r, msg))
            return {"route": r.name, "baseline": active, "sent": 0, "error": err}
        return self._deliver(r, all_alerts, set(events), now, now_dt, max_id)

    # ------------------------------------------------------------------ 지표 판정
    def _log_enricher(self, snap: dict, get_acct, now_dt):
        """보낼 지표 알림에 그 시간대 로그를 붙이는 함수 (같은 알림은 경로가 여러 개여도 한 번만 조회)."""
        if not self.metric_logs.get("enabled"):
            return None
        fetch = self._log_fetch
        if fetch is None:
            from ..aws import fetch_log_events as fetch
        cache: dict = {}

        def enrich(alerts: list[dict]):
            todo = [a for a in alerts if a.get("event") == "metrics" and a["key"] not in cache]
            logs_attach.attach(todo, snap, get_acct, self.metric_logs, fetch, now_dt, tz_hours=self.tz)
            for a in todo:
                cache[a["key"]] = a.get("detail", "")
            for a in alerts:
                if a.get("event") == "metrics" and cache.get(a["key"]):
                    a["detail"] = cache[a["key"]]
        return enrich

    def run_metrics(self, snap: dict, get_acct, now_dt: datetime | None = None) -> list[dict]:
        """지표 임계값 점검 한 번. get_acct(계정 이름) → AWS 세션."""
        if not self.metrics_enabled:
            self.metric_status = {"at": None, "skipped": "규칙 또는 '지표' 를 받는 경로 없음"}
            return []
        t = time.time()
        alerts, errors = metrics_mod.evaluate(self.rules, snap.get("dbs") or [], get_acct, now_dt)
        self.metric_status = {"at": self.clock(), "alerts": alerts, "errors": errors, "seconds": round(time.time() - t, 1),
                              **self.metric_plan(snap.get("dbs") or [])}
        results = []
        enrich = self._log_enricher(snap, get_acct, now_dt)
        with self._lock:
            for r in self.routes:
                if "metrics" not in r.events:
                    continue
                mine = [a for a in alerts if r.wants(a)]
                try:
                    if not r.store.scope_ready(METRICS):
                        r.store.baseline(mine, self.clock(), METRICS)
                        msg = {"text": f"{self.site} 지표 임계값 알림을 시작합니다. 현재 기준을 넘은 항목 {len(mine)}건 — "
                                       f"앞으로 새로 넘거나 상태가 바뀐 것만 알립니다."}
                        results.append({"route": r.name, "baseline": len(mine), "sent": 0,
                                        "error": self._send(r, self._with_channel(r, msg))})
                        continue
                    results.append(self._deliver(r, mine, {"metrics"}, self.clock(), now_dt, enrich=enrich))
                except Exception as e:  # noqa: BLE001
                    r.status = {"at": self.clock(), "error": f"{type(e).__name__}: {e}"[:200]}
                    results.append({"route": r.name, "error": r.status["error"]})
        return results

    def start_metric_loop(self, get_snapshot, get_acct):
        """백그라운드: 점검 주기마다 run_metrics (설정을 바꾸면 바로 새 주기로)."""
        def loop():
            while True:
                self._wake.wait(timeout=self.metric_interval * 60)
                self._wake.clear()
                try:
                    if self.metrics_enabled:
                        self.run_metrics(get_snapshot(), get_acct)
                except Exception as e:  # noqa: BLE001
                    self.metric_status = {"at": self.clock(), "errors": [f"{type(e).__name__}: {e}"[:200]]}
        threading.Thread(target=loop, name="notify-metrics", daemon=True).start()

    # ------------------------------------------------------------------ 알림별 정책
    def policy_for(self, r: Route, item: dict) -> dict:
        """알림(또는 반복 방지 기록) → 반복 주기 · 해소 · 조용한 시간 (개별 값 > 경로 · 공통 값)."""
        defaults = {"repeat_hours": r.repeat_hours, "resolved": r.resolved, "quiet_hours": r.quiet_hours}
        return policy_mod.effective(self.conf, policy_mod.pid_of(item), defaults)

    def _quiet_fn(self, now_dt):
        return lambda spec: in_quiet(spec, self.tz, now_dt)

    # ------------------------------------------------------------------ 보내기
    def _deliver(self, r: Route, alerts: list[dict], events: set, now: float, now_dt, max_id=None, enrich=None) -> dict:
        if r.store.route_muted(now):  # 경로 음소거: 보내지 않고 기록도 하지 않음 (끝난 뒤 계속되는 문제는 알림)
            return {"route": r.name, "skipped": "muted", "sent": 0}
        held: set = set()
        send, gone = r.store.plan(alerts, r.repeat_hours, r.resolved, now, events,
                                  policy=lambda x: self.policy_for(r, x), quiet=self._quiet_fn(now_dt), held=held)
        if max_id is not None:  # 조용한 시간이라 보류한 변경 이력은 다음에 다시 읽도록
            held_ids = [int(k.split("|", 1)[1]) for k in held if k.startswith("chg|")]
            if held_ids:
                max_id = min(max_id, min(held_ids) - 1)
        if not send and not gone:
            if max_id is not None:
                r.store.set_meta("last_change_id", max_id)
            r.store.commit(alerts, [], [], now, events, keep=held)
            res = {"route": r.name, "sent": 0, "resolved": 0}
            if held:
                res["skipped"] = "quiet_hours"
                res["held"] = len(held)
            return res
        if enrich:
            enrich(send[:r.max_items])  # 실제로 보낼 알림에만 로그 첨부
        payload = slack.build_message(self.site, send, gone, self.base_url, r.max_items, r.channel)
        err = self._send(r, payload)
        if err:  # 보내지 못하면 기록하지 않음 → 다음 판정 때 다시 시도
            return {"route": r.name, "sent": 0, "error": err}
        if max_id is not None:
            r.store.set_meta("last_change_id", max_id)
        r.store.commit(alerts, send, gone, now, events, keep=held)
        return {"route": r.name, "sent": len(send), "resolved": len(gone), "held": len(held)}

    @staticmethod
    def _with_channel(r: Route, msg: dict) -> dict:
        return {**msg, "channel": r.channel} if r.channel else msg

    def _send(self, r: Route, payload: dict) -> str | None:
        try:
            self.sender(r.webhook, payload)
            r.status = {"at": self.clock(), "ok": True}
            return None
        except slack.SlackError as e:
            msg = f"{e} (환경변수 {r.webhook_env})"
            r.status = {"at": self.clock(), "error": msg}
            return msg

    def send_test(self, name: str | None = None) -> list[dict]:
        out = []
        for r in (self.all_routes if name else self.routes):
            if name and r.name != name:
                continue
            msg = {"text": f"{self.site} 알림 테스트 — {datetime.now(timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M')} "
                           f"(경로 '{r.name}'{', 채널 ' + r.channel if r.channel else ''}, 종류 {', '.join(r.events)})"}
            out.append({"route": r.name, "error": self._send(r, self._with_channel(r, msg))})
        return out
