"""웹 앱 핵심: Flask 객체, 실행 중 상태(Service · 버전 분석 · 표시 시간대).

create_app() 이 상태를 채우고, 다른 모듈은 svc() · core.DISPLAY_TZ 처럼 실행 시점에 읽는다.
"""
from __future__ import annotations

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
NOTIFIER = None  # dbaradar.notify.Notifier (notify 설정이 있을 때)


DISPLAY_TZ = timezone(timedelta(hours=9))


def svc() -> Service:
    assert SERVICE is not None
    return SERVICE
