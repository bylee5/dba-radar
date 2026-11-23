"""알림별 정책: 반복 주기 · 해소 알림 · 조용한 시간을 알림(종류 · 지표 규칙)마다 따로.

정책 ID
  event:<종류>   changes · replication · checks · collect_errors (수집 후 판정)
  rule:<규칙 id> 지표 임계값 규칙
값이 None 이면 '공통 따름' (경로 · 공통 설정 값). 조용한 시간은 "" 이면 '항상 보냄', "HH:MM-HH:MM" 이면 그 시간.

설정 위치
  notify.event_policies: {replication: {repeat_hours: 1, resolved: true, quiet_hours: ""}, ...}
  notify.rules[]: 각 규칙에 repeat_hours · resolved · quiet_hours
"""
from __future__ import annotations

POLICY_KEYS = ("repeat_hours", "resolved", "quiet_hours")


def pid_of(alert: dict) -> str:
    """알림 → 정책 ID (알림에 policy 가 없으면 종류로)."""
    return alert.get("policy") or f'event:{alert.get("event", "")}'


def overrides(conf: dict, pid: str) -> dict:
    """설정에서 이 정책의 개별 값 (없는 항목은 빠짐)."""
    kind, _, ident = pid.partition(":")
    src = {}
    if kind == "event":
        src = (conf.get("event_policies") or {}).get(ident) or {}
    elif kind == "rule":
        src = next((r for r in (conf.get("rules") or []) if r.get("id") == ident), {}) or {}
    return {k: src[k] for k in POLICY_KEYS if k in src and src[k] is not None}


def effective(conf: dict, pid: str, defaults: dict) -> dict:
    """개별 값 > 경로 · 공통 값. defaults = {"repeat_hours", "resolved", "quiet_hours"}."""
    return {**defaults, **overrides(conf, pid)}


def form_id(pid: str) -> str:
    """정책 ID → 화면 입력 이름에 쓸 수 있는 형태 (event:replication → event-replication)."""
    return pid.replace(":", "-")
