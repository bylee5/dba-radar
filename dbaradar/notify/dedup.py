"""같은 알림 반복 방지.

알림마다 key · state 를 기억해 두고 다음 규칙으로 보낼 것만 고른다.
  - 처음 보는 key                         → 보냄
  - 같은 key 인데 state 가 바뀜 (예: 중지 → 오류) → 다시 보냄
  - 같은 key · 같은 state 가 계속됨         → repeat_hours 가 지났을 때만 다시 (0 이면 다시 안 보냄)
  - 이전에 있던 key 가 사라짐 (문제 해소)     → resolved 설정이면 '해소' 를 한 번 보냄
  - state 가 "once" 인 알림 (변경 이력)     → 한 번만
조용한 시간(quiet_hours)에는 보내지 않고 기록도 하지 않는다 → 조용한 시간이 끝난 뒤 첫 수집 때 보낸다.
상태는 JSON 파일(data/notify-<이름>.json)에 저장한다 (재시작해도 유지).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

ONCE_TTL = 7 * 86400  # 한 번만 보내는 알림(변경 이력) 기록 보관 기간


class DedupStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self.data = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("alerts"), dict):
                return d
        except (OSError, ValueError):
            pass
        return {"alerts": {}, "meta": {}}

    @property
    def initialized(self) -> bool:
        return bool(self.data.get("meta", {}).get("initialized"))

    def save(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def meta(self, k, default=None):
        return self.data.get("meta", {}).get(k, default)

    def set_meta(self, k, v):
        self.data.setdefault("meta", {})[k] = v

    def plan(self, alerts: list[dict], repeat_hours: float, resolved: bool, now: float | None = None):
        """(보낼 알림, 해소된 알림) — 아직 기록하지 않음 (보내기에 성공한 뒤 commit)."""
        now = time.time() if now is None else now
        seen = self.data["alerts"]
        send, current = [], set()
        for a in alerts:
            current.add(a["key"])
            prev = seen.get(a["key"])
            if prev is None:
                send.append({**a, "why": "new"})
            elif a["state"] == "once":
                continue
            elif prev["state"] != a["state"]:
                send.append({**a, "why": "changed", "prev_state": prev["state"]})
            elif repeat_hours > 0 and now - prev["last_sent"] >= repeat_hours * 3600:
                send.append({**a, "why": "repeat", "since": prev["first"]})
        gone = []
        if resolved:
            for k, prev in seen.items():
                if k not in current and prev["state"] != "once" and not prev.get("resolved"):
                    gone.append({**prev, "key": k, "why": "resolved"})
        return send, gone

    def commit(self, alerts: list[dict], sent: list[dict], gone: list[dict], now: float | None = None):
        """보낸 알림 기록 + 현재 없는 알림 정리. alerts 는 이번에 계산한 전체 (보내지 않은 것 포함)."""
        now = time.time() if now is None else now
        with self._lock:
            seen = self.data["alerts"]
            current = {a["key"] for a in alerts}
            for a in sent:
                prev = seen.get(a["key"], {})
                seen[a["key"]] = {"state": a["state"], "first": prev.get("first", now) if a.get("why") != "changed" else now,
                                  "last_sent": now, "count": prev.get("count", 0) + 1, "severity": a["severity"],
                                  "title": a["title"], "event": a["event"], "account": a.get("account", ""),
                                  "path": a.get("path", "/")}
            for g in gone:
                seen.pop(g["key"], None)
            # 한 번만 보내는 알림은 일정 기간 뒤 정리, 그 외 사라진 알림은 해소 알림을 안 쓰는 경우에도 정리
            for k in list(seen):
                v = seen[k]
                if v["state"] == "once":
                    if now - v["last_sent"] > ONCE_TTL:
                        seen.pop(k)
                elif k not in current:
                    seen.pop(k)
            self.save()

    def baseline(self, alerts: list[dict], now: float | None = None):
        """처음 켰을 때: 지금 있는 문제를 '이미 알림' 으로 기록 (켜자마자 수십 건이 쏟아지지 않도록)."""
        now = time.time() if now is None else now
        for a in alerts:
            self.data["alerts"][a["key"]] = {"state": a["state"], "first": now, "last_sent": now, "count": 0,
                                             "severity": a["severity"], "title": a["title"], "event": a["event"],
                                             "account": a.get("account", ""), "path": a.get("path", "/")}
        self.set_meta("initialized", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        self.save()


def parse_quiet(spec: str | None):
    """'23:00-08:00' → (시작 분, 끝 분). 잘못된 값이면 None."""
    if not spec:
        return None
    try:
        a, b = spec.split("-")
        ha, ma = (int(x) for x in a.strip().split(":"))
        hb, mb = (int(x) for x in b.strip().split(":"))
        return ha * 60 + ma, hb * 60 + mb
    except ValueError:
        return None


def in_quiet(spec: str | None, tz_offset_hours: float, now: datetime | None = None) -> bool:
    q = parse_quiet(spec)
    if not q:
        return False
    now = (now or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=tz_offset_hours)))
    m = now.hour * 60 + now.minute
    start, end = q
    return start <= m < end if start <= end else (m >= start or m < end)
