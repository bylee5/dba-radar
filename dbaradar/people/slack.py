"""Slack Web API 로 사용자 조회 (Bot Token).

필요한 권한(scope)
  users:read           사용자 목록 · 접속 상태 (users.list · users.getPresence)
  users:read.email     메일 주소
  users.profile:read   상태(휴가 · 회의) · 사용자 정의 필드(LDAP · 자리 등) (users.profile.get · team.profile.get)

토큰은 비밀값이므로 환경변수로만 받고, 오류 메시지 · 로그에 남기지 않는다.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://slack.com/api/"
HANGUL = re.compile(r"[가-힣]")

# Slack 오류 코드 → 안내
HINTS = {
    "not_authed": "토큰이 없습니다",
    "invalid_auth": "토큰이 올바르지 않습니다",
    "token_revoked": "토큰이 폐기되었습니다",
    "account_inactive": "토큰을 만든 앱 · 사용자가 비활성화되었습니다",
    "missing_scope": "Slack 앱 권한(scope)이 부족합니다",
    "ratelimited": "Slack 호출 한도를 넘었습니다. 잠시 후 다시 시도하세요",
    "user_not_found": "사용자를 찾을 수 없습니다",
}


class SlackApiError(Exception):
    def __init__(self, code: str, needed: str = ""):
        self.code, self.needed = code, needed
        msg = HINTS.get(code, "Slack API 오류")
        super().__init__(f"{msg} ({code}{', 필요: ' + needed if needed else ''})")


def _http(url: str, token: str, timeout: float = 15) -> tuple[int, dict, dict]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (고정된 slack.com 주소)
            return r.status, dict(r.headers), json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        body = {}
        try:
            body = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            pass
        return e.code, dict(e.headers or {}), body


class SlackClient:
    """Slack Web API 호출. http(url, token) → (status, headers, json) 를 바꿔 끼우면 테스트에서 가짜 응답."""

    def __init__(self, token: str, http=None, sleep=time.sleep, max_retries: int = 3):
        self.token = token
        self.http = http or _http
        self.sleep = sleep
        self.max_retries = max_retries

    def call(self, method: str, **params) -> dict:
        if not self.token:
            raise SlackApiError("not_authed")
        url = API + method + ("?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}) if params else "")
        for attempt in range(self.max_retries + 1):
            status, headers, body = self.http(url, self.token)
            if status == 429 and attempt < self.max_retries:  # 호출 한도 → Retry-After 만큼 쉬고 다시
                self.sleep(min(float(headers.get("Retry-After") or 1), 60))
                continue
            if status == 429:
                raise SlackApiError("ratelimited")
            if not body.get("ok"):
                raise SlackApiError(body.get("error") or f"http_{status}", body.get("needed") or "")
            return body
        raise SlackApiError("ratelimited")

    def users(self) -> list[dict]:
        """워크스페이스 전체 사용자 (페이지 나누기)."""
        out, cursor = [], None
        while True:
            body = self.call("users.list", limit=200, cursor=cursor)
            out += body.get("members") or []
            cursor = (body.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out

    def field_labels(self) -> dict:
        """사용자 정의 프로필 필드 id → 이름."""
        body = self.call("team.profile.get")
        return {f["id"]: f.get("label") or "" for f in (body.get("profile") or {}).get("fields") or []}

    def profile(self, user_id: str) -> dict:
        return self.call("users.profile.get", user=user_id).get("profile") or {}

    def presence(self, user_id: str) -> str:
        return self.call("users.getPresence", user=user_id).get("presence") or ""


# ----------------------------------------------------------------------------- Slack 사용자 → 사람
def split_names(*names) -> tuple[str, str]:
    """이름 후보 중 한글이 들어간 것 → 한글 이름, 아닌 것 → 영어 이름."""
    ko = en = ""
    for n in names:
        n = (n or "").strip()
        if not n:
            continue
        if HANGUL.search(n):
            ko = ko or n
        else:
            en = en or n
    return ko, en


def custom_fields(profile: dict, labels: dict, mapping: dict) -> dict:
    """프로필 사용자 정의 필드 → {항목: 값}. mapping: {항목: 필드 이름} (이름은 대소문자 무시)."""
    by_label = {(lbl or "").strip().lower(): fid for fid, lbl in labels.items()}
    raw = profile.get("fields") or {}
    out = {}
    for key, label in (mapping or {}).items():
        fid = by_label.get(str(label).strip().lower())
        val = ((raw.get(fid) or {}).get("value") or "").strip() if fid else ""
        if val:
            out[key] = val
    return out


def status_of(profile: dict, now: float) -> dict:
    """프로필 상태 (만료된 상태는 무시)."""
    exp = int(profile.get("status_expiration") or 0)
    if exp and exp < now:
        return {"text": "", "emoji": "", "expires": 0}
    return {"text": (profile.get("status_text") or "").strip(), "emoji": profile.get("status_emoji") or "", "expires": exp}


def normalize(member: dict, team_id: str = "") -> dict:
    """users.list 의 사용자 하나 → 사람 (source=slack)."""
    p = member.get("profile") or {}
    ko, en = split_names(p.get("real_name") or member.get("real_name"), p.get("display_name"),
                         p.get("real_name_normalized"), p.get("display_name_normalized"))
    email = (p.get("email") or "").strip().lower()
    return {
        "slack_id": member.get("id") or "",
        "team_id": member.get("team_id") or p.get("team") or team_id,
        "email": email,
        "name_ko": ko, "name_en": en,
        "display_name": (p.get("display_name") or "").strip(),
        "title": (p.get("title") or "").strip(),
        "phone": (p.get("phone") or "").strip(),
        "deleted": bool(member.get("deleted")),
        "guest": bool(member.get("is_restricted") or member.get("is_ultra_restricted")),
        "bot": bool(member.get("is_bot")) or member.get("id") == "USLACKBOT",
        "tz": member.get("tz") or "",
        "avatar": p.get("image_48") or "",
        "status_raw": {"status_text": p.get("status_text"), "status_emoji": p.get("status_emoji"),
                       "status_expiration": p.get("status_expiration")},
        "fields": {},
    }
