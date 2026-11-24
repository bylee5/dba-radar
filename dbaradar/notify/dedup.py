"""같은 알림 반복 방지.

알림마다 key · state 를 기억해 두고 다음 규칙으로 보낼 것만 고른다.
  - 처음 보는 key                         → 보냄
  - 같은 key 인데 state 가 바뀜 (예: 중지 → 오류) → 다시 보냄
  - 같은 key · 같은 state 가 계속됨         → repeat_hours 가 지났을 때만 다시 (0 이면 다시 안 보냄)
  - 이전에 있던 key 가 사라짐 (문제 해소)     → resolved 설정이면 '해소' 를 한 번 보냄
  - state 가 "once" 인 알림 (변경 이력)     → 한 번만
조용한 시간(quiet_hours)에는 보내지 않고 기록도 하지 않는다 → 조용한 시간이 끝난 뒤 첫 수집 때 보낸다.
음소거: 알림 하나(key) 또는 경로 전체를 1시간 ~ 무기한 동안 보내지 않는다 (해소 알림도 보내지 않음).
판정 범위(events): 수집 후 판정(변경 · 복제 · 점검 · 조회 실패)과 지표 점검은 따로 돌기 때문에,
  한쪽 판정에서 다른 쪽 알림을 '사라짐(해소)' 으로 보지 않도록 기록을 종류(event)별로 나눠 다룬다.
상태는 JSON 파일(data/notify-<이름>.json)에 저장한다 (재시작해도 유지).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

ONCE_TTL = 7 * 86400  # 한 번만 보내는 알림(변경 이력) 기록 보관 기간
FOREVER = "forever"
# 반복 주기 · 음소거 기간 선택지 (시간)
REPEAT_CHOICES = [(0, "한 번만 (다시 안 보냄)"), (0.25, "15분"), (0.5, "30분"), (1, "1시간"), (3, "3시간"), (6, "6시간"),
                  (12, "12시간"), (24, "1일"), (72, "3일"), (168, "1주일")]
MUTE_CHOICES = [(1, "1시간"), (6, "6시간"), (24, "1일"), (168, "1주일"), (720, "1달 (30일)"), (FOREVER, "무기한 (해제할 때까지)")]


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
        return {"alerts": {}, "meta": {}, "mutes": {}}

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

    # ------------------------------------------------------------------ 음소거
    @staticmethod
    def _until(hours, now: float):
        return FOREVER if hours == FOREVER else now + float(hours) * 3600

    @staticmethod
    def _active(until, now: float) -> bool:
        return until == FOREVER or (isinstance(until, (int, float)) and until > now)

    def mute(self, key: str, hours, title: str = "", by: str = "", now: float | None = None):
        now = time.time() if now is None else now
        with self._lock:
            self.data.setdefault("mutes", {})[key] = {"until": self._until(hours, now), "title": title, "at": now, "by": by}
            self.save()

    def unmute(self, key: str):
        with self._lock:
            self.data.setdefault("mutes", {}).pop(key, None)
            self.save()

    def mute_route(self, hours, by: str = "", now: float | None = None):
        now = time.time() if now is None else now
        self.set_meta("route_mute", {"until": self._until(hours, now), "at": now, "by": by})
        self.save()

    def unmute_route(self):
        self.data.setdefault("meta", {}).pop("route_mute", None)
        self.save()

    def route_muted(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        m = self.meta("route_mute")
        return bool(m) and self._active(m.get("until"), now)

    @staticmethod
    def server_key(pid: str, server: str) -> str:
        """'알림 × 서버' 음소거 키 (예: rule:cpu80@<DB 키>)."""
        return f"{pid}@{server}"

    def muted(self, key: str, now: float | None = None, item: dict | None = None) -> bool:
        """알림 하나(key) 음소거 또는 '알림 × 서버' 음소거 (item 의 policy · server)."""
        now = time.time() if now is None else now
        mutes = self.data.get("mutes", {})
        m = mutes.get(key)
        if m and self._active(m.get("until"), now):
            return True
        if item and item.get("server"):
            pid = item.get("policy") or f'event:{item.get("event", "")}'
            m = mutes.get(self.server_key(pid, item["server"]))
            return bool(m) and self._active(m.get("until"), now)
        return False

    def mutes(self, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        return sorted(({"key": k, **v} for k, v in self.data.get("mutes", {}).items() if self._active(v.get("until"), now)),
                      key=lambda m: m.get("at", 0), reverse=True)

    def prune(self, valid_events: set) -> bool:
        """이 받는 곳에서 더는 보내지 않는 알림(지웠거나 받는 곳에서 뺀 알림)의 기록 · 시작 기준점 정리.
        다시 넣으면 처음처럼 지금 있는 문제를 기준점으로 기록하고 시작한다. 반환: 바뀐 것이 있는지."""
        with self._lock:
            seen = self.data.setdefault("alerts", {})
            drop = [k for k, v in seen.items() if v.get("event") not in valid_events]
            for k in drop:
                seen.pop(k)
            meta = self.data.setdefault("meta", {})
            scopes = meta.get("scopes") or []
            keep = [s for s in scopes if s.partition(":")[2] in valid_events and s.startswith("alert:")]
            cursors = [k for k in meta if k.startswith("chg:") and k[4:] not in valid_events]
            for k in cursors:
                meta.pop(k)
            changed = bool(drop or cursors or keep != scopes)
            meta["scopes"] = keep
            if changed:
                self.save()
            return changed

    # ------------------------------------------------------------------ 판정
    def scope_ready(self, scope: str) -> bool:
        return scope in (self.meta("scopes") or [])

    def plan(self, alerts: list[dict], repeat_hours: float, resolved: bool, now: float | None = None, events=None,
             policy=None, quiet=None, held: set | None = None):
        """(보낼 알림, 해소된 알림) — 아직 기록하지 않음 (보내기에 성공한 뒤 commit).
        events: 이번 판정의 종류 (그 종류의 기록만 '사라짐' 판단). None 이면 전체.
        policy(알림 또는 기록) → {repeat_hours, resolved, quiet_hours}: 알림별 정책 (없으면 인자 값).
        quiet(조용한 시간) → bool: 지금 조용한 시간인지. 조용한 시간에 걸린 알림 · 해소는 보내지 않고 held 에 담는다
        (commit 에 넘기면 기록을 지우지 않아 끝난 뒤 보냄)."""
        now = time.time() if now is None else now
        seen = self.data["alerts"]
        held = held if held is not None else set()

        def pol(x):
            p = policy(x) if policy else None
            return p or {"repeat_hours": repeat_hours, "resolved": resolved, "quiet_hours": None}

        send, current = [], set()
        for a in alerts:
            current.add(a["key"])
            if self.muted(a["key"], now, a):
                continue
            p = pol(a)
            if quiet and quiet(p.get("quiet_hours")):
                held.add(a["key"])
                continue
            prev = seen.get(a["key"])
            rh = float(p.get("repeat_hours") or 0)
            if prev is None:
                send.append({**a, "why": "new"})
            elif a["state"] == "once":
                continue
            elif prev["state"] != a["state"]:
                send.append({**a, "why": "changed", "prev_state": prev["state"]})
            elif rh > 0 and now - prev["last_sent"] >= rh * 3600:
                send.append({**a, "why": "repeat", "since": prev["first"]})
        gone = []
        for k, prev in seen.items():
            if k in current or prev["state"] == "once" or (events is not None and prev.get("event") not in events) \
                    or self.muted(k, now, prev):
                continue
            p = pol(prev)
            if not p.get("resolved"):
                continue
            if quiet and quiet(p.get("quiet_hours")):
                held.add(k)
                continue
            gone.append({**prev, "key": k, "why": "resolved"})
        return send, gone

    def commit(self, alerts: list[dict], sent: list[dict], gone: list[dict], now: float | None = None, events=None,
               keep: set | None = None):
        """보낸 알림 기록 + 현재 없는 알림 정리. alerts 는 이번에 계산한 전체 (보내지 않은 것 포함).
        keep: 조용한 시간이라 보류한 키 (사라졌어도 지우지 않음 → 끝난 뒤 해소 알림)."""
        keep = keep or set()
        now = time.time() if now is None else now
        with self._lock:
            seen = self.data["alerts"]
            current = {a["key"] for a in alerts}
            mutes = self.data.setdefault("mutes", {})
            for k in [k for k, v in mutes.items() if not self._active(v.get("until"), now)]:
                mutes.pop(k)  # 끝난 음소거 정리
            for a in sent:
                prev = seen.get(a["key"], {})
                seen[a["key"]] = {"state": a["state"], "first": prev.get("first", now) if a.get("why") != "changed" else now,
                                  "last_sent": now, "count": prev.get("count", 0) + 1, "severity": a["severity"],
                                  "title": a["title"], "event": a["event"], "account": a.get("account", ""),
                                  "path": a.get("path", "/"), "policy": a.get("policy"),
                                  "server": a.get("server"), "server_label": a.get("server_label")}
            for g in gone:
                seen.pop(g["key"], None)
            # 한 번만 보내는 알림은 일정 기간 뒤 정리, 그 외 사라진 알림은 해소 알림을 안 쓰는 경우에도 정리
            for k in list(seen):
                v = seen[k]
                if v["state"] == "once":
                    if now - v["last_sent"] > ONCE_TTL:
                        seen.pop(k)
                elif k not in current and k not in keep and (events is None or v.get("event") in events):
                    seen.pop(k)
            self.save()

    def baseline(self, alerts: list[dict], now: float | None = None, scope: str = "main"):
        """처음 켰을 때(범위별): 지금 있는 문제를 '이미 알림' 으로 기록 (켜자마자 수십 건이 쏟아지지 않도록)."""
        now = time.time() if now is None else now
        for a in alerts:
            self.data["alerts"][a["key"]] = {"state": a["state"], "first": now, "last_sent": now, "count": 0,
                                             "severity": a["severity"], "title": a["title"], "event": a["event"],
                                             "account": a.get("account", ""), "path": a.get("path", "/"),
                                             "policy": a.get("policy"), "server": a.get("server"),
                                             "server_label": a.get("server_label")}
        if scope == "main":
            self.set_meta("initialized", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        scopes = set(self.meta("scopes") or [])
        scopes.add(scope)
        self.set_meta("scopes", sorted(scopes))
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
