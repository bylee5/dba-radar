"""입사일 · 퇴사일 · 근무 개월 수.

Slack 은 입사일을 따로 주지 않으므로 다음 순서로 찾는다 (HR API 를 붙이면 HR 값을 우선).
  입사일  ① 프로필 사용자 정의 필드 (people.slack.fields.hire_date, 예: "입사일")
          ② 프로필 start_date (Slack 에 HR 연동이 된 경우)
          ③ Slack 에 처음 나타난 날 (추정 — 첫 수집 때 이미 있던 사람은 알 수 없음)
  퇴사일  ① 프로필 사용자 정의 필드 (people.slack.fields.leave_date)
          ② Slack 계정이 비활성화되거나 사라진 것을 확인한 날 (추정)
근무 개월 수는 입사일부터 퇴사일(없으면 오늘)까지 꽉 찬 달 수.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone

DATE_RE = re.compile(r"^\s*(\d{4})\s*[-./년]?\s*(\d{1,2})\s*[-./월]?\s*(\d{1,2})\s*일?\s*$")


def parse_date(v) -> date | None:
    """"2019-03-04" · "2019.3.4" · "2019/03/04" · "20190304" · "2019년 3월 4일" → date. 못 읽으면 None."""
    if isinstance(v, date):
        return v
    m = DATE_RE.match(str(v or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def epoch_date(ts, tz=timezone.utc) -> date | None:
    return datetime.fromtimestamp(float(ts), tz).date() if ts else None


def months_between(start: date, end: date) -> int:
    """꽉 찬 달 수 (2024-01-15 → 2024-03-14 는 1개월). 거꾸로면 0."""
    n = (end.year - start.year) * 12 + (end.month - start.month) - (1 if end.day < start.day else 0)
    return max(0, n)


def months_text(n: int | None) -> str:
    if n is None:
        return ""
    if n == 0:
        return "1개월 미만"
    y, m = divmod(n, 12)
    return " ".join(x for x in (f"{y}년" if y else "", f"{m}개월" if m else "") if x)


def tenure(fields: dict, profile_start: str, first_seen, left_at, deleted: bool, today: date, tz,
           seen_src: str = "Slack 처음 확인 (추정)", gone_src: str = "Slack 비활성 확인 (추정)") -> dict:
    """화면용 입사일 · 퇴사일 · 근무 개월 수 (출처 표시 포함)."""
    hire, hire_src = parse_date(fields.get("hire_date")), "프로필"
    if not hire:
        hire, hire_src = parse_date(profile_start), "프로필"
    if not hire and first_seen:
        hire, hire_src = epoch_date(first_seen, tz), seen_src
    leave, leave_src = parse_date(fields.get("leave_date")), "프로필"
    if not leave and deleted and left_at:
        leave, leave_src = epoch_date(left_at, tz), gone_src
    if hire and (leave or not deleted):  # 퇴사했는데 퇴사일을 모르면 개월 수도 모름
        months = months_between(hire, min(leave, today) if leave else today)
    else:
        months = None
    return {"hire_date": hire.isoformat() if hire else "", "hire_src": hire_src if hire else "",
            "leave_date": leave.isoformat() if leave else "", "leave_src": leave_src if leave else "",
            "months": months, "months_text": months_text(months)}
