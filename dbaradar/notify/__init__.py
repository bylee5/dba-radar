"""알림 (Slack 웹훅).

알림은 사이트의 [알림 설정 → ＋ 알림 만들기] 에서 하나씩 만든다.
  알림 하나 = 항목 + 조건 + 대상(계정 · 유형) + 받는 곳(Slack 대상) + 반복 주기 · 해소 · 조용한 시간
  항목: CloudWatch 지표 (CPU · 디스크 · 메모리 · IOPS · 네트워크 …)                      → metrics.py, 지표 점검 주기마다
        데이터 수집 항목 (DMS · DTS 복제, DB 로그 오류, 내부 도메인 변경, DB 인벤토리 서버 추가 · 삭제,
                          이벤트, 권장사항, S3 · OSS, Lambda · FC, 로드밸런서, DB 설정 변경, 조회 실패)
                                                                                         → alerts.py, 수집이 끝날 때마다
판정 결과는 받는 곳(Slack 대상)마다 반복을 걸러(dedup) 보낸다(slack).
알림을 새로 만들거나 받는 곳에 새로 넣으면, 그때 있는 문제는 기록만 하고 시작 안내 한 번 — 이후 새로 생기거나
상태가 바뀐 것만 보낸다 (알림마다 따로).

config.yaml 예시 (사이트에서 저장하면 data/notify-settings.json 에 저장되고 이 값이 우선) — config.example.yaml 참고
  notify:
    base_url: https://dbaradar.example.com
    slack: [{name: dba, webhook_env: SLACK_WEBHOOK_URL, channel: "#dba-alert"}]
    alerts:
      - {id: repl, name: 복제 오류, source: data, topic: replication, destinations: [dba]}
      - {id: cpu80, name: CPU 80%, source: metric, metric: cpu, op: ">=", threshold: 80, minutes: 10, destinations: [dba]}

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
from . import catalog
from . import config as config_mod
from . import logs_attach
from . import metrics as metrics_mod
from . import policy as policy_mod
from . import slack
from .dedup import DedupStore, in_quiet

DEFAULT_WEBHOOK_ENV = "SLACK_WEBHOOK_URL"


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name or "default")[:60]


def _chg_cursor(aid: str) -> str:
    return f"chg:{aid}"


class Route:
    """받는 곳 하나 (Slack 웹훅 하나 + 선택 채널)."""

    def __init__(self, conf: dict, data_dir: str):
        self.name = conf.get("name") or "default"
        self.webhook_env = conf.get("webhook_env") or DEFAULT_WEBHOOK_ENV
        self.channel = (conf.get("channel") or "").strip()
        self.enabled = conf.get("enabled", True) is not False   # 사이트에서 '일시 중지' 가능
        self.store = DedupStore(os.path.join(data_dir, f"notify-{_safe_name(self.name)}.json"))
        self.status: dict = {}

    @property
    def webhook(self) -> str:
        return os.environ.get(self.webhook_env, "")

    @property
    def webhook_set(self) -> bool:
        return bool(self.webhook)

    def records(self) -> list[dict]:
        """반복 방지 기록 중 진행 중인 문제 (화면 표시용, 심각한 것 · 오래된 것 먼저)."""
        out = [{"key": k, **v, "muted": self.store.muted(k)} for k, v in self.store.data.get("alerts", {}).items()
               if v.get("state") != "once"]
        order = {"bad": 0, "warn": 1, "info": 2}
        return sorted(out, key=lambda r: (order.get(r.get("severity"), 9), r.get("first", 0)))


def rule_of(a: dict) -> dict:
    """지표 알림 → metrics.evaluate 의 규칙."""
    return {"id": a["id"], "name": a.get("name"), "metric": a["metric"], "op": a.get("op", ">="),
            "threshold": a.get("threshold", 0), "minutes": a.get("minutes", 10),
            "kinds": a.get("kinds") or list(metrics_mod.TARGET_KINDS), "accounts": a.get("accounts") or ["*"],
            "severity": a.get("severity", "warn"), "enabled": True}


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
        # DB 로그 오류 요약: (스냅샷, fetch) → {DB 키: {count, more, last_ts, last_msg, recent}}.
        # fetch=False 면 이미 조회해 둔 값만 (화면 · 미리보기 — 로그를 새로 읽지 않음). 웹에서 연결 (web/__init__.py)
        self.db_log_source = None
        conf, self.source = config_mod.load(self.config_notify, data_dir)
        self._apply(conf)

    # ------------------------------------------------------------------ 설정
    def _apply(self, conf: dict):
        self.conf = conf
        self.settings = {**self.base_settings, "notify": conf}
        self.base_url = (conf.get("base_url") or "").strip()
        self.all_routes = [Route(r, self.data_dir) for r in (conf.get("slack") or []) if isinstance(r, dict)]
        self.routes = [r for r in self.all_routes if r.enabled]
        self.alerts = [dict(a) for a in conf.get("alerts") or [] if isinstance(a, dict) and a.get("id")
                       and (a.get("source") == "data" and a.get("topic") in catalog.DATA_TOPICS
                            or a.get("source") == "metric" and a.get("metric") in metrics_mod.METRICS)]
        self.repeat_hours = float(conf.get("repeat_hours", 24) or 0)
        self.resolved = bool(conf.get("resolved", True))
        self.quiet_hours = conf.get("quiet_hours") or ""
        self.max_items = int(conf.get("max_items") or 20)
        self.metric_interval = max(1, int(conf.get("metric_interval_minutes") or 10))
        self.metric_logs = logs_attach.conf_of(conf)
        for r in self.all_routes:   # 지웠거나 받는 곳에서 뺀 알림의 기록 정리
            r.store.prune({a["id"] for a in self.alerts if r.name in (a.get("destinations") or [])})

    def reconfigure(self, conf: dict, by: str = ""):
        """사이트에서 저장: 파일에 기록하고 즉시 반영 (반복 방지 기록 · 음소거는 받는 곳 이름별로 유지)."""
        with self._lock:
            config_mod.save(conf, self.data_dir, by)
            self.source = "site"
            self._apply(config_mod.normalize(conf))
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

    def alert(self, aid: str) -> dict | None:
        return next((a for a in self.alerts if a["id"] == aid), None)

    def active(self, a: dict) -> bool:
        """켜져 있고 보낼 수 있는 받는 곳(사용 중)이 하나 이상."""
        return a.get("enabled", True) is not False and any(r.name in (a.get("destinations") or []) for r in self.routes)

    def alerts_for(self, r: Route, source: str | None = None) -> list[dict]:
        return [a for a in self.alerts if a.get("enabled", True) is not False and r.name in (a.get("destinations") or [])
                and (source is None or a.get("source") == source)]

    def reset(self, name: str) -> bool:
        """반복 방지 기록 초기화 (음소거는 유지) → 다음 판정 때 현재 문제를 기준점으로 다시 기록하고 시작 안내."""
        r = self.route(name)
        if not r:
            return False
        with self._lock:
            r.store.data = {"alerts": {}, "meta": {}, "mutes": r.store.data.get("mutes", {})}
            r.store.save()
        return True

    # ------------------------------------------------------------------ 항목 계산
    def _stamp(self, a: dict, items: list[dict]) -> list[dict]:
        """알림 항목에 알림 설정을 표시: 키 앞에 알림 id (알림마다 따로 반복 방지), 정책 · 이름."""
        pid = policy_mod.pid_for(a["id"])
        return [{**x, "key": f'{a["id"]}|{x["key"]}', "event": a["id"], "policy": pid, "alert_name": a.get("name") or "",
                 "source": a.get("source")} for x in items]

    @staticmethod
    def _matches(a: dict, x: dict) -> bool:
        if not any(fnmatch.fnmatchcase(x.get("account") or "", str(p)) for p in (a.get("accounts") or ["*"])):
            return False
        kinds = a.get("kinds") or []
        if kinds and x.get("db_kind") and x["db_kind"] not in kinds:
            return False
        if a.get("source") == "data":
            return alerts_mod.SEVERITY_RANK.get(x.get("severity"), 0) >= alerts_mod.SEVERITY_RANK.get(a.get("min_severity") or "info", 0)
        return True

    def data_items(self, a: dict, snap: dict, changes=None, now_dt: datetime | None = None, fetch: bool = True) -> list[dict]:
        src = self.db_log_source
        db_logs = (lambda: src(snap, fetch) or {}) if src else None
        items = alerts_mod.for_topic(a["topic"], snap, self.settings, changes, a.get("options"), now_dt, db_logs)
        return self._stamp(a, [x for x in items if self._matches(a, x)])

    def _recent_changes(self, history, days: int = 1) -> list[dict]:
        return list(reversed(history.changes(days=days))) if history is not None else []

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
        """'알림 × 서버' 음소거 — route 가 '*' 이면 모든 받는 곳. 반환: 적용한 받는 곳 수."""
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
        """이 알림에서 음소거한 서버 (받는 곳 중 하나라도) — [{server, label, until, routes}]."""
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
        a = policy_mod.find({"alerts": self.alerts}, pid)
        return (a.get("name") or a["id"]) if a else pid.partition(":")[2]

    def server_options(self, pid: str, snap: dict) -> list[tuple[str, str]]:
        """이 알림을 서버별로 음소거할 때 고를 수 있는 서버 (DB · 복제 작업 · 도메인 레코드 · 계정)."""
        a = policy_mod.find({"alerts": self.alerts}, pid)
        if not a:
            return []
        dbs = snap.get("dbs") or []
        if a.get("source") == "metric":
            rule = rule_of(a)
            return [(d["key"], f'{d.get("label") or d["id"]} ({d["account"]})')
                    for d in metrics_mod.targets(dbs) if metrics_mod.applies(rule, d)]
        t = a.get("topic")
        if t == "replication":
            out = [(f'dms:{x["account"]}:{x["region"]}:{x["id"]}', f'DMS {x["id"]} ({x["account"]})')
                   for x in snap.get("dms") or [] if x.get("kind") in ("task", "serverless")]
            out += [(f'dts:{j["account"]}:{j["region"]}:{j["id"]}', f'DTS {j.get("name") or j["id"]} ({j["account"]})')
                    for j in snap.get("dts") or []]
            return out
        if t == "domain":
            return [(f'r53|{r["account"]}|{r["zone_id"]}|{r["name"]}|{r["rtype"]}|{r.get("routing", "")}',
                     f'{r["name"]} ({r["rtype"]} · {r["account"]})') for r in snap.get("records") or [] if r.get("zone_id")]
        if t == "s3":
            return [(f's3:{b["account"]}:{b["name"]}', f'{b["name"]} ({b["account"]})') for b in snap.get("s3") or []]
        if t == "lambda":
            return [(f'fn:{f["account"]}:{f["region"]}:{f["name"]}', f'{f["name"]} ({f["account"]} · {f["region"]})')
                    for f in snap.get("lambdas") or []]
        if t == "lb":
            seen = {}
            for x in snap.get("elbs") or []:
                seen.setdefault(f'lb:{x["account"]}:{x["region"]}:{x["lb_name"]}', f'{x["lb_name"]} ({x["account"]} · {x["region"]})')
            return list(seen.items())
        if t == "collect_errors":
            return [(f"acct:{x}", f"계정 {x}") for x in sorted({d["account"] for d in dbs} | {e["account"] for e in snap.get("errors") or []})]
        return [(d["key"], f'{d.get("label") or d["id"]} ({d["kind"]} · {d["account"]})')
                for d in dbs if d.get("role") == "cluster" or not d.get("cluster_id")]

    def mute_route(self, route: str, hours, by: str = "") -> bool:
        r = self.route(route)
        if not r:
            return False
        r.store.mute_route(hours, by, self.clock()) if hours else r.store.unmute_route()
        return True

    # ------------------------------------------------------------------ 상태
    @property
    def enabled(self) -> bool:
        return bool(self.routes) and any(self.active(a) for a in self.alerts)

    def metric_alerts(self) -> list[dict]:
        return [a for a in self.alerts if a.get("source") == "metric" and self.active(a)]

    @property
    def metrics_enabled(self) -> bool:
        return bool(self.metric_alerts())

    def metric_plan(self, dbs: list[dict], extra: list[dict] | None = None) -> dict:
        """화면 표시용: 점검할 (DB, 지표) 수 · 1회 조회 지표 수 · 월 예상 비용. extra: 저장 전 알림(편집 화면 미리 계산)."""
        rules = [rule_of(a) for a in self.metric_alerts() + (extra or [])]
        pairs = metrics_mod.plan_queries(rules, dbs)
        n = metrics_mod.query_count(pairs)
        return {"dbs": len({d["key"] for d, _ in pairs}), "pairs": len(pairs), "queries": n, "active": bool(rules),
                "monthly_usd": metrics_mod.monthly_cost(n, self.metric_interval)}

    def status(self, snap: dict, history=None, now_dt: datetime | None = None) -> list[dict]:
        """알림별 현재 상태: ok(정상) · problem(문제 N건) · info(최근 24시간 N건 — 변경 · 이벤트) · off(꺼짐) · pending(점검 전)."""
        rows = []
        met = self.metric_status.get("alerts") or []
        recent = None
        for a in self.alerts:
            pid = policy_mod.pid_for(a["id"])
            dests = a.get("destinations") or []
            row = {"pid": pid, "id": a["id"], "alert": a, "name": a.get("name") or a["id"], "source": a.get("source"),
                   "item": catalog.item_name(a), "condition": catalog.condition_text(a), "routes": dests,
                   "routes_off": [d for d in dests if not (self.route(d) and self.route(d).enabled)], "items": [], "count": 0}
            if a.get("enabled", True) is False:
                row.update(state="off", note="꺼짐")
            elif not self.active(a):
                row.update(state="off", note="받는 곳 없음")
            elif a.get("source") == "metric":
                items = [x for x in met if x.get("event") == a["id"]]
                if not self.metric_status.get("at"):
                    row.update(state="pending", note="아직 점검 전")
                else:
                    row.update(state="problem" if items else "ok", items=items, count=len(items))
            elif a["topic"] in alerts_mod.HISTORY_TOPICS:
                recent = self._recent_changes(history) if recent is None else recent
                items = self.data_items(a, snap, recent, now_dt)
                row.update(state="info", items=items, count=len(items), note=f"최근 24시간 {len(items)}건")
            elif a["topic"] == "events":
                items = self.data_items(a, snap, None, now_dt, fetch=False)
                row.update(state="info", items=items, count=len(items), note=f"최근 24시간 {len(items)}건")
            else:   # 화면 표시: DB 로그는 이미 조회해 둔 값만
                items = self.data_items(a, snap, None, now_dt, fetch=False)
                row.update(state="problem" if items else "ok", items=items, count=len(items))
            rows.append(row)
        for row in rows:  # 심각도별 건수 · 음소거 중인 건수 (받는 곳 하나라도) · 서버별 음소거
            row["by_sev"] = {s: sum(1 for x in row["items"] if x.get("severity") == s) for s in ("bad", "warn", "info")}
            for x in row["items"]:
                x["muted"] = any(r.store.muted(x["key"], self.clock(), x) for r in self.all_routes)
            row["muted"] = sum(1 for x in row["items"] if x["muted"])
            row["server_mutes"] = self.server_mutes(row["pid"])
        return rows

    def _gather(self, r: Route, snap: dict, history, now_dt, peek: bool = False):
        """받는 곳 하나의 데이터 알림: (시작 전 알림 [(알림, 항목)], 판정할 알림 id, 항목, 변경 이력 커서 {id: 새 최대 id})."""
        starting, ready, items, cursors = [], [], [], {}
        for a in self.alerts_for(r, "data"):
            scope = policy_mod.pid_for(a["id"])
            hist = a["topic"] in alerts_mod.HISTORY_TOPICS
            if not r.store.scope_ready(scope):
                starting.append((a, [] if hist else self.data_items(a, snap, None, now_dt, fetch=not peek)))
                continue
            rows = []
            if hist and history is not None:
                last = int(r.store.meta(_chg_cursor(a["id"])) or 0)
                rows = history.changes_after(last)
                cursors[a["id"]] = max([c["id"] for c in rows], default=last)
            items += self.data_items(a, snap, rows, now_dt, fetch=not peek)
            ready.append(a["id"])
        return starting, ready, items, cursors

    def preview(self, snap: dict, history=None, now_dt: datetime | None = None) -> list[dict]:
        """지금 수집 결과로 계산했을 때 받는 곳별로 보낼 알림 (보내지도 기록하지도 않음). 지표는 마지막 점검 결과."""
        out = []
        met = self.metric_status.get("alerts") or []
        for r in self.all_routes:
            starting, ready, items, _ = self._gather(r, snap, history, now_dt, peek=True)
            ids = {a["id"] for a in self.alerts_for(r, "metric")}
            if self.metric_status.get("at"):
                for a in self.alerts_for(r, "metric"):
                    if not r.store.scope_ready(policy_mod.pid_for(a["id"])):
                        starting.append((a, [x for x in met if x.get("event") == a["id"]]))
                        ids.discard(a["id"])
                items += [x for x in met if x.get("event") in ids]
                ready += list(ids)
            held: set = set()
            send, gone = r.store.plan(items, self.repeat_hours, self.resolved, self.clock(), events=set(ready),
                                      policy=self.policy_for, quiet=self._quiet_fn(now_dt), held=held)
            out.append({"route": r.name, "enabled": r.enabled, "starting": [(a.get("name") or a["id"], len(xs)) for a, xs in starting],
                        "active": items, "send": send, "gone": gone, "held": len(held), "muted": r.store.route_muted(self.clock())})
        return out

    # ------------------------------------------------------------------ 시작 안내 · 기준점
    def _start(self, r: Route, starting: list, now: float, history=None) -> tuple[int, str | None]:
        """처음 판정하는 알림: 지금 있는 것은 '이미 알림' 으로 기록하고 안내 한 번."""
        if not starting:
            return 0, None
        parts = []
        for a, items in starting:
            r.store.baseline([x for x in items if not x.get("from_history")], now, policy_mod.pid_for(a["id"]))
            if a.get("source") == "data" and a["topic"] in alerts_mod.HISTORY_TOPICS:
                r.store.set_meta(_chg_cursor(a["id"]), history.max_change_id() if history is not None else 0)
                parts.append(f"'{a.get('name') or a['id']}'")
            else:
                parts.append(f"'{a.get('name') or a['id']}' (지금 해당 {len(items)}건)")
        r.store.save()
        msg = {"text": f"{self.site} 알림을 시작합니다: {', '.join(parts)} — 지금 있는 것은 기록만 하고, "
                       f"앞으로 새로 생기거나 상태가 바뀐 것만 보냅니다."}
        return sum(len(x) for _, x in starting), self._send(r, self._with_channel(r, msg))

    # ------------------------------------------------------------------ 수집 후 판정
    def run(self, snap: dict, history=None, now_dt: datetime | None = None) -> list[dict]:
        """한 번 실행. 반환: 받는 곳별 결과 [{route, sent, resolved, baseline, error}] (화면 · 테스트용)."""
        results = []
        with self._lock:  # 수집이 겹쳐도 같은 알림을 두 번 보내지 않도록
            for r in self.routes:
                if not self.alerts_for(r, "data"):
                    continue
                try:
                    results.append(self._run_route(r, snap, history, now_dt))
                except Exception as e:  # noqa: BLE001 - 알림 실패가 수집을 막지 않도록
                    r.status = {"at": self.clock(), "error": f"{type(e).__name__}: {e}"[:200]}
                    results.append({"route": r.name, "error": r.status["error"]})
        return results

    def _run_route(self, r: Route, snap: dict, history, now_dt) -> dict:
        now = self.clock()
        starting, ready, items, cursors = self._gather(r, snap, history, now_dt)
        n_base, start_err = self._start(r, starting, now, history)
        res = {"route": r.name, "sent": 0, "resolved": 0}
        if ready:
            res = self._deliver(r, items, set(ready), now, now_dt, cursors)
        if starting:
            res["baseline"] = n_base
            res["started"] = [a["id"] for a, _ in starting]
            if start_err and not res.get("error"):
                res["error"] = start_err
        return res

    # ------------------------------------------------------------------ 지표 판정
    def _log_enricher(self, snap: dict, get_acct, now_dt):
        """보낼 지표 알림에 그 시간대 로그를 붙이는 함수 (같은 알림은 받는 곳이 여러 개여도 한 번만 조회)."""
        if not self.metric_logs.get("enabled"):
            return None
        fetch = self._log_fetch
        if fetch is None:
            from ..aws import fetch_log_events as fetch
        cache: dict = {}

        def enrich(alerts: list[dict]):
            todo = [a for a in alerts if a.get("source") == "metric" and a["key"] not in cache]
            logs_attach.attach(todo, snap, get_acct, self.metric_logs, fetch, now_dt, tz_hours=self.tz)
            for a in todo:
                cache[a["key"]] = a.get("detail", "")
            for a in alerts:
                if a.get("source") == "metric" and cache.get(a["key"]):
                    a["detail"] = cache[a["key"]]
        return enrich

    def run_metrics(self, snap: dict, get_acct, now_dt: datetime | None = None) -> list[dict]:
        """지표 임계값 점검 한 번. get_acct(계정 이름) → AWS 세션."""
        mas = self.metric_alerts()
        if not mas:
            self.metric_status = {"at": None, "skipped": "켜진 지표 알림(받는 곳 포함)이 없음"}
            return []
        t = time.time()
        found, errors = metrics_mod.evaluate([rule_of(a) for a in mas], snap.get("dbs") or [], get_acct, now_dt)
        by_id = {a["id"]: a for a in mas}
        stamped = []
        for x in found:
            a = by_id.get(x["policy"].partition(":")[2])
            if a:
                stamped += self._stamp(a, [x])
        self.metric_status = {"at": self.clock(), "alerts": stamped, "errors": errors, "seconds": round(time.time() - t, 1),
                              **self.metric_plan(snap.get("dbs") or [])}
        results = []
        enrich = self._log_enricher(snap, get_acct, now_dt)
        with self._lock:
            for r in self.routes:
                mine = self.alerts_for(r, "metric")
                if not mine:
                    continue
                try:
                    starting = [(a, [x for x in stamped if x["event"] == a["id"]]) for a in mine
                                if not r.store.scope_ready(policy_mod.pid_for(a["id"]))]
                    ready = {a["id"] for a in mine} - {a["id"] for a, _ in starting}
                    n_base, start_err = self._start(r, starting, self.clock())
                    res = {"route": r.name, "sent": 0, "resolved": 0}
                    if ready:
                        res = self._deliver(r, [x for x in stamped if x["event"] in ready], ready, self.clock(), now_dt,
                                            enrich=enrich)
                    if starting:
                        res.update(baseline=n_base, started=[a["id"] for a, _ in starting])
                        if start_err and not res.get("error"):
                            res["error"] = start_err
                    results.append(res)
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
    def policy_for(self, item: dict) -> dict:
        """알림 항목(또는 반복 방지 기록) → 반복 주기 · 해소 · 조용한 시간 (알림별 값 > 공통 값)."""
        defaults = {"repeat_hours": self.repeat_hours, "resolved": self.resolved, "quiet_hours": self.quiet_hours}
        return policy_mod.effective(self.conf, policy_mod.pid_of(item), defaults)

    def _quiet_fn(self, now_dt):
        return lambda spec: in_quiet(spec, self.tz, now_dt)

    # ------------------------------------------------------------------ 보내기
    def _deliver(self, r: Route, items: list[dict], events: set, now: float, now_dt, cursors: dict | None = None,
                 enrich=None) -> dict:
        if r.store.route_muted(now):  # 받는 곳 음소거: 보내지 않고 기록도 하지 않음 (끝난 뒤 계속되는 문제는 알림)
            return {"route": r.name, "skipped": "muted", "sent": 0}
        held: set = set()
        send, gone = r.store.plan(items, self.repeat_hours, self.resolved, now, events,
                                  policy=self.policy_for, quiet=self._quiet_fn(now_dt), held=held)
        cursors = dict(cursors or {})
        for k in held:   # 조용한 시간이라 보류한 변경 이력은 다음에 다시 읽도록 (알림별 커서)
            aid, _, rest = k.partition("|")
            if rest.startswith("chg|") and aid in cursors:
                cursors[aid] = min(cursors[aid], int(rest.split("|", 1)[1]) - 1)

        def save_cursors():
            for aid, v in cursors.items():
                r.store.set_meta(_chg_cursor(aid), v)

        if not send and not gone:
            save_cursors()
            r.store.commit(items, [], [], now, events, keep=held)
            res = {"route": r.name, "sent": 0, "resolved": 0}
            if held:
                res["skipped"] = "quiet_hours"
                res["held"] = len(held)
            return res
        if enrich:
            enrich(send[:self.max_items])  # 실제로 보낼 알림에만 로그 첨부
        payload = slack.build_message(self.site, send, gone, self.base_url, self.max_items, r.channel)
        err = self._send(r, payload)
        if err:  # 보내지 못하면 기록하지 않음 → 다음 판정 때 다시 시도
            return {"route": r.name, "sent": 0, "error": err}
        save_cursors()
        r.store.commit(items, send, gone, now, events, keep=held)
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
            names = [a.get("name") or a["id"] for a in self.alerts_for(r)]
            msg = {"text": f"{self.site} 알림 테스트 — {datetime.now(timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M')} "
                           f"(받는 곳 '{r.name}'{', 채널 ' + r.channel if r.channel else ''}, "
                           f"알림 {len(names)}개{': ' + ', '.join(names[:10]) if names else ''})"}
            out.append({"route": r.name, "error": self._send(r, self._with_channel(r, msg))})
        return out
