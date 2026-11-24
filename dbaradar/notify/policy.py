"""알림별 정책: 반복 주기 · 해소 알림 · 조용한 시간을 알림마다 따로.

정책 ID = "alert:<알림 id>" (사용자가 만든 알림 하나).
값이 없으면 '공통 따름' (공통 설정 값). 조용한 시간은 "" 이면 '항상 보냄', "HH:MM-HH:MM" 이면 그 시간.

설정 위치: notify.alerts[] 의 각 알림에 repeat_hours · resolved · quiet_hours
"""
from __future__ import annotations

POLICY_KEYS = ("repeat_hours", "resolved", "quiet_hours")


def pid_for(alert_id: str) -> str:
    return f"alert:{alert_id}"


def pid_of(item: dict) -> str:
    """알림 항목(또는 반복 방지 기록) → 정책 ID."""
    return item.get("policy") or pid_for(item.get("event", ""))


def find(conf: dict, pid: str) -> dict | None:
    kind, _, ident = pid.partition(":")
    if kind != "alert":
        return None
    return next((a for a in (conf.get("alerts") or []) if a.get("id") == ident), None)


def overrides(conf: dict, pid: str) -> dict:
    """설정에서 이 알림의 개별 값 (없는 항목은 빠짐)."""
    src = find(conf, pid) or {}
    return {k: src[k] for k in POLICY_KEYS if k in src and src[k] is not None}


def effective(conf: dict, pid: str, defaults: dict) -> dict:
    """개별 값 > 공통 값. defaults = {"repeat_hours", "resolved", "quiet_hours"}."""
    return {**defaults, **overrides(conf, pid)}


def form_id(pid: str) -> str:
    """정책 ID → 화면 입력 이름에 쓸 수 있는 형태 (alert:cpu80 → alert-cpu80)."""
    return pid.replace(":", "-")
