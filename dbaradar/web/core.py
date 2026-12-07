"""웹 앱 핵심: Flask 객체, 실행 중 상태(Service · 버전 분석 · 알림 · 표시 시간대).

create_app() 이 상태를 채우고, 다른 모듈은 svc() · core.DISPLAY_TZ 처럼 실행 시점에 읽는다.
"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import timedelta, timezone

from flask import Flask

from ..service import Service


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 프로젝트 폴더
# 템플릿 · 정적 파일은 프로젝트 폴더의 templates/ · static/
app = Flask("dbaradar", root_path=ROOT)

SERVICE: Service | None = None
VERSIONS: "VersionAnalyzer | None" = None
VERSION_RESULT: dict = {}
NOTIFIER = None  # dbaradar.notify.Notifier
PEOPLE = None  # dbaradar.people.Directory (사람 찾기)
AUDIT = None  # dbaradar.audit.AuditLog (감사 로그)
DISPLAY_TZ = timezone(timedelta(hours=9))
# 설정 변경 폼의 CSRF 토큰용 비밀값 (프로세스마다 새로 — 재시작하면 열려 있던 폼은 다시 열어야 함)
_FORM_SECRET = os.urandom(32)


def svc() -> Service:
    assert SERVICE is not None
    return SERVICE


def form_token(purpose: str) -> str:
    return hmac.new(_FORM_SECRET, purpose.encode(), hashlib.sha256).hexdigest()


def form_token_ok(purpose: str, token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(form_token(purpose), token)
