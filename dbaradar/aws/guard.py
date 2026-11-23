"""권한 없음(AccessDenied) 기억.

IAM 권한은 계정 단위이므로 한 리전에서 AccessDenied 가 나면 다른 리전도 같다 → 일정 시간 다시 호출하지 않는다.
"""
from __future__ import annotations

import threading
import time

from botocore.exceptions import ClientError


# IAM 권한은 계정 단위이므로 한 리전에서 AccessDenied 가 나면 다른 리전도 같다 → 일정 시간 다시 호출하지 않음
_DENIED: dict[tuple, tuple[float, str]] = {}
_DENIED_LOCK = threading.Lock()
DENIED_TTL = 6 * 3600


def denied_cached(acct, action: str) -> str | None:
    ent = _DENIED.get((acct.name, action))
    return ent[1] if ent and time.time() - ent[0] < DENIED_TTL else None


def remember_denied(acct, action: str, msg: str):
    with _DENIED_LOCK:
        _DENIED[(acct.name, action)] = (time.time(), msg)


def clear_denied():
    with _DENIED_LOCK:
        _DENIED.clear()


class CachedDenied(Exception):
    """이전에 확인한 권한 없음 (API 를 다시 호출하지 않음)."""


def guarded(acct, action: str, fn):
    """권한 없음이 기억돼 있으면 호출하지 않고 CachedDenied, 처음 AccessDenied 면 기억 후 다시 발생."""
    msg = denied_cached(acct, action)
    if msg:
        raise CachedDenied(msg)
    try:
        return fn()
    except ClientError as e:
        if is_denied(e):
            remember_denied(acct, action, str(e))
        raise


def is_denied(e: Exception) -> bool:
    code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
    return "AccessDenied" in code or "AccessDenied" in str(e) or "not authorized" in str(e)
