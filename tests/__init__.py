"""DBA Radar 테스트.

실행 (프로젝트 루트에서):
    .venv/Scripts/python -m unittest discover -s tests -v        # Windows
    .venv/bin/python -m unittest discover -s tests -v            # Linux

외부 클라우드 · vCenter · 실제 DB 에는 접속하지 않습니다 (가짜 응답 · 데모 데이터 사용).
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
