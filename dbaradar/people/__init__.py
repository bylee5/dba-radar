"""사람 찾기 (사내 HR API · Slack 프로필 — 메일 주소로 같은 사람을 묶고 HR 값을 우선)."""
from .directory import FILTERS, Directory
from .hr import HrApiError, HrClient
from .slack import SlackApiError, SlackClient

__all__ = ["Directory", "FILTERS", "HrApiError", "HrClient", "SlackApiError", "SlackClient"]
