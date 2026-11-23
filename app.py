"""DBA Radar — 여러 AWS · 알리바바 클라우드 계정과 사내 VMware 의 DB 통합 조회 웹 (실행 진입점).

실행:
    python app.py                 # config.yaml 사용
    python app.py --demo          # 클라우드 연결 없이 샘플 데이터로 실행
환경변수:
    DBARADAR_CONFIG=path.yaml     # 설정 파일 경로
    DBARADAR_BASIC_AUTH=user:pass # 지정 시 HTTP Basic 인증 적용

화면 코드는 dbaradar/web/ 에 있다.
"""
from __future__ import annotations

import argparse
import os

from dbaradar.web import app, create_app, svc

__all__ = ["app", "create_app", "svc"]

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="DBA Radar")
    ap.add_argument("--config", help="설정 파일 경로 (기본: config.yaml)")
    ap.add_argument("--demo", action="store_true", help="샘플 데이터로 실행")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    create_app(args.config, demo=args.demo or os.environ.get("DBARADAR_DEMO") == "1")
    app.run(host=args.host, port=args.port, threaded=True)
