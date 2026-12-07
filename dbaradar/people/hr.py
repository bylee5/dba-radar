"""사내 HR API (재직자 · 외부 인력 목록) — Bearer 토큰, 토큰은 환경변수로만.

응답: {"code": "0000", "message": ..., "error": ..., "data": [사람, ...]} (페이지 나누기 없음)
  UserIdx 고유 번호 · UserId LDAP 계정 · UserName 한글 이름 · EnName 영어 이름 · Email · CorpEmail
  CellPhone · DeptName 부서 · PositionName 직책 · GradeName 직급 · CrewSyncType (Google 내부 · Out 외부)
입사일 · 퇴사일 · 자리 · 휴가는 없다 — 퇴사는 재직자 목록에서 사라진 날로 기록한다.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

UNSET = ("", "미지정", "-")


class HrApiError(Exception):
    def __init__(self, msg: str, status: int = 0):
        super().__init__(msg)
        self.status = status


def _http(url: str, token: str, timeout: float = 30) -> bytes:
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class HrClient:
    def __init__(self, token: str, active_url: str, external_url: str = "", http=None):
        self.token = (token or "").strip()
        if self.token.lower().startswith("bearer "):  # "Bearer xxx" 로 넣어도 됨
            self.token = self.token[7:].strip()
        self.active_url, self.external_url = active_url, external_url
        self.http = http or _http

    def _list(self, url: str) -> list[dict]:
        if not self.token:
            raise HrApiError("HR API 토큰이 없습니다")
        try:
            body = self.http(url, self.token)
        except urllib.error.HTTPError as e:
            hint = {401: "토큰이 올바르지 않거나 만료되었습니다", 403: "권한이 없습니다"}.get(e.code, "")
            raise HrApiError(f"HR API HTTP {e.code}" + (f" — {hint}" if hint else ""), e.code) from None
        except (urllib.error.URLError, OSError) as e:
            raise HrApiError(f"HR API 에 접속하지 못했습니다 — {getattr(e, 'reason', e)}") from None
        try:
            d = json.loads(body)
        except ValueError:
            raise HrApiError("HR API 응답이 JSON 이 아닙니다") from None
        if not isinstance(d, dict) or str(d.get("code")) != "0000" or not isinstance(d.get("data"), list):
            msg = d.get("message") or d.get("error") if isinstance(d, dict) else ""
            raise HrApiError(f"HR API 오류 (code {d.get('code') if isinstance(d, dict) else '?'})"
                             + (f" — {msg}" if msg else ""))
        return [r for r in d["data"] if isinstance(r, dict)]

    def users(self) -> list[dict]:
        """재직자 전체 (외부 인력 포함) → 정리된 사람 목록. 외부 인력 목록은 있으면 '외부' 표시에 함께 쓴다."""
        rows = self._list(self.active_url)
        ext = {str(r.get("UserIdx")) for r in self._list(self.external_url)} if self.external_url else set()
        return [p for p in (normalize_hr(r, ext) for r in rows) if p["hr_id"]]


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def normalize_hr(r: dict, external_ids: set | frozenset = frozenset()) -> dict:
    hid = _s(r.get("UserIdx"))
    role, grade = _s(r.get("PositionName")), _s(r.get("GradeName"))
    return {
        "hr_id": hid,
        "ldap": _s(r.get("UserId")),
        "name_ko": _s(r.get("UserName")),
        "name_en": _s(r.get("EnName")),
        "email": _s(r.get("Email")).lower(),
        "corp_email": _s(r.get("CorpEmail")).lower(),
        "phone": _s(r.get("CellPhone")),
        "dept": _s(r.get("DeptName")),
        "role": "" if role in UNSET else role,
        "grade": "" if grade in UNSET else grade,
        "external": _s(r.get("CrewSyncType")).lower() == "out" or hid in external_ids,
    }
