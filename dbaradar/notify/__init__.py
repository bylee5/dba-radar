"""알림 (Slack 웹훅).

수집이 한 번 끝날 때마다 Notifier.run() 이 알림을 계산하고(alerts), 반복을 걸러(dedup), Slack 으로 보낸다(slack).

config.yaml 예시
  notify:
    base_url: https://dbaradar.example.com   # 메시지 속 링크 (없으면 링크 없이 글자만)
    repeat_hours: 24                          # 계속되는 문제는 24시간마다 다시 알림 (0: 다시 안 보냄)
    resolved: true                            # 문제가 사라지면 '해소' 한 번 알림
    quiet_hours: "23:00-08:00"                # (선택) 이 시간에는 보내지 않고 끝난 뒤 모아서
    max_items: 20                             # 메시지 하나에 넣을 최대 건수 (나머지는 '외 N건')
    slack:
      - name: dba                             # 채널 구분용 이름 (상태 파일 data/notify-dba.json)
        webhook_env: SLACK_WEBHOOK_URL        # 웹훅 주소가 들어 있는 환경변수 이름 (주소는 설정 파일에 넣지 않음)
        events: [changes, replication, checks, collect_errors]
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
from . import slack
from .dedup import DedupStore, in_quiet

DEFAULT_WEBHOOK_ENV = "SLACK_WEBHOOK_URL"


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name or "default")[:60]


class Route:
    """알림을 보낼 곳 하나 (Slack 채널 웹훅 하나)."""

    def __init__(self, conf: dict, defaults: dict, data_dir: str):
        self.name = conf.get("name") or "default"
        self.webhook_env = conf.get("webhook_env") or DEFAULT_WEBHOOK_ENV
        self.events = tuple(e for e in (conf.get("events") or alerts_mod.EVENTS) if e in alerts_mod.EVENTS)
        self.min_rank = alerts_mod.SEVERITY_RANK.get(conf.get("min_severity") or defaults.get("min_severity") or "warn", 1)
        self.accounts = conf.get("accounts") or ["*"]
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

    def wants(self, a: dict) -> bool:
        return (a["event"] in self.events and alerts_mod.SEVERITY_RANK.get(a["severity"], 0) >= self.min_rank
                and any(fnmatch.fnmatchcase(a.get("account") or "", str(p)) for p in self.accounts))


class Notifier:
    def __init__(self, settings: dict, data_dir: str = "data", site_name: str | None = None, sender=None, clock=time.time):
        self.settings = settings
        conf = settings.get("notify") or {}
        self.base_url = (conf.get("base_url") or "").strip()
        self.site = site_name or settings.get("site_name") or "DBA Radar"
        self.tz = float(settings.get("display_utc_offset_hours", 9))
        self.routes = [Route(r, conf, data_dir) for r in (conf.get("slack") or []) if isinstance(r, dict)]
        self.sender = sender or slack.send
        self.clock = clock
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.routes)

    def run(self, snap: dict, history=None, now_dt: datetime | None = None) -> list[dict]:
        """한 번 실행. 반환: 경로별 결과 [{route, sent, resolved, skipped, error}] (화면 · 테스트용)."""
        results = []
        with self._lock:  # 수집이 겹쳐도 같은 알림을 두 번 보내지 않도록
            for r in self.routes:
                try:
                    results.append(self._run_route(r, snap, history, now_dt))
                except Exception as e:  # noqa: BLE001 - 알림 실패가 수집을 막지 않도록
                    r.status = {"at": self.clock(), "error": f"{type(e).__name__}: {e}"[:200]}
                    results.append({"route": r.name, "error": r.status["error"]})
        return results

    def _run_route(self, r: Route, snap: dict, history, now_dt) -> dict:
        now = self.clock()
        last_id = int(r.store.meta("last_change_id") or 0)
        new_changes = history.changes_after(last_id) if (history is not None and "changes" in r.events) else []
        all_alerts = [a for a in alerts_mod.build(snap, self.settings, new_changes, r.events) if r.wants(a)]
        max_id = max([c["id"] for c in new_changes], default=last_id)

        if not r.store.initialized:  # 처음 켰을 때: 지금 있는 문제는 기록만 하고 시작 안내 한 번
            r.store.baseline([a for a in all_alerts if a["state"] != "once"], now)
            r.store.set_meta("last_change_id", history.max_change_id() if history is not None else 0)
            r.store.save()
            active = sum(1 for a in all_alerts if a["state"] != "once")
            msg = {"text": f"{self.site} Slack 알림을 시작합니다. 현재 확인이 필요한 항목 {active}건 — "
                           f"앞으로 새로 생기거나 상태가 바뀐 것만 알립니다."}
            err = self._send(r, msg)
            return {"route": r.name, "baseline": active, "sent": 0, "error": err}

        if in_quiet(r.quiet_hours, self.tz, now_dt):
            return {"route": r.name, "skipped": "quiet_hours", "sent": 0}

        send, gone = r.store.plan(all_alerts, r.repeat_hours, r.resolved, now)
        if not send and not gone:
            r.store.set_meta("last_change_id", max_id)
            r.store.commit(all_alerts, [], [], now)
            return {"route": r.name, "sent": 0, "resolved": 0}
        payload = slack.build_message(self.site, send, gone, self.base_url, r.max_items)
        err = self._send(r, payload)
        if err:  # 보내지 못하면 기록하지 않음 → 다음 수집 때 다시 시도
            return {"route": r.name, "sent": 0, "error": err}
        r.store.set_meta("last_change_id", max_id)
        r.store.commit(all_alerts, send, gone, now)
        return {"route": r.name, "sent": len(send), "resolved": len(gone)}

    def _send(self, r: Route, payload: dict) -> str | None:
        try:
            self.sender(r.webhook, payload)
            r.status = {"at": self.clock(), "ok": True}
            return None
        except slack.SlackError as e:
            msg = f"{e} (환경변수 {r.webhook_env})"
            r.status = {"at": self.clock(), "error": msg}
            return msg

    def send_test(self) -> list[dict]:
        out = []
        for r in self.routes:
            msg = {"text": f"{self.site} 알림 테스트 — {datetime.now(timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M')} "
                           f"(경로 '{r.name}', 종류 {', '.join(r.events)})"}
            out.append({"route": r.name, "error": self._send(r, msg)})
        return out
