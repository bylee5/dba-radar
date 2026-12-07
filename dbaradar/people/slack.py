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
# "Ben(이범용)" · "이범용 (Ben)" — 표시 이름 하나에 영어 · 한글 이름을 함께 쓰는 형식
PAIRED = re.compile(r"^\s*([^()（）]+?)\s*[(（]\s*([^()（）]+?)\s*[)）]\s*$")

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
def _paired(n: str) -> tuple[str, str] | None:
    """"Ben(이범용)" → ("이범용", "Ben"). 괄호 앞뒤 중 하나만 한글일 때만 나눈다 ("김하늘(DBA팀)" 같은 건 그대로)."""
    m = PAIRED.match(n)
    if not m:
        return None
    a, b = m.group(1), m.group(2)
    if HANGUL.search(a) and not HANGUL.search(b):
        return a, b
    if HANGUL.search(b) and not HANGUL.search(a):
        return b, a
    return None


def split_names(*names) -> tuple[str, str]:
    """이름 후보 중 한글이 들어간 것 → 한글 이름, 아닌 것 → 영어 이름. "Ben(이범용)" 은 둘로 나눈다 (나눈 값 우선)."""
    ko = en = ""
    pko = pen = ""
    for n in names:
        n = (n or "").strip()
        if not n:
            continue
        pair = _paired(n)
        if pair:
            pko, pen = pko or pair[0], pen or pair[1]
        elif HANGUL.search(n):
            ko = ko or n
        else:
            en = en or n
    return pko or ko, pen or en


def split_title(title: str) -> tuple[str, str]:
    """직함 "DB운영팀/팀원" → ("DB운영팀", "팀원"). 마지막 / 를 기준으로 나누고, / 가 없으면 부서 없이 직책만."""
    title = (title or "").strip()
    dept, sep, role = title.rpartition("/")
    if sep and dept.strip() and role.strip():
        return dept.strip(), role.strip()
    return "", title


def photo_of(profile: dict) -> str:
    """프로필 사진 (큰 것부터)."""
    for k in ("image_512", "image_192", "image_original", "image_72", "image_48"):
        if profile.get(k):
            return profile[k]
    return ""


def reading_of(profile: dict) -> str:
    """영어 이름의 한글 읽기 ("Ben" → "벤"): Slack 프로필의 이름 발음. 대명사 칸에 적은 경우도 한글 한 단어면 쓴다."""
    v = (profile.get("name_pronunciation") or "").strip()
    if v:
        return v
    v = (profile.get("pronouns") or "").strip()
    return v if v and HANGUL.search(v) and "/" not in v and " " not in v else ""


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
        "name_ko": ko, "name_en": en, "name_en_ko": reading_of(p),
        "display_name": (p.get("display_name") or "").strip(),
        "title": (p.get("title") or "").strip(),
        "phone": (p.get("phone") or "").strip(),
        "deleted": bool(member.get("deleted")),
        "guest": bool(member.get("is_restricted") or member.get("is_ultra_restricted")),
        "bot": bool(member.get("is_bot")) or member.get("id") == "USLACKBOT",
        "tz": member.get("tz") or "",
        "avatar": p.get("image_72") or p.get("image_48") or "",
        "photo": photo_of(p),
        "start_date": str(p.get("start_date") or "").strip(),  # HR 연동된 워크스페이스에서만
        "status_raw": {"status_text": p.get("status_text"), "status_emoji": p.get("status_emoji"),
                       "status_expiration": p.get("status_expiration")},
        "fields": {},
    }
