"""요청 공통 처리: Basic 인증, 첫 수집 대기 화면, [새로고침]."""
from __future__ import annotations

import base64
import hmac
import os

from flask import Response, redirect, request, url_for

from . import core
from .core import app, svc


@app.before_request
def basic_auth():
    cred = os.environ.get("DBARADAR_BASIC_AUTH")
    if not cred:
        return None
    if request.path.startswith("/api/netcheck/") and request.headers.get("X-DBARadar-Token"):
        return None  # 에이전트 API: 라우트에서 토큰을 검사
    header = request.headers.get("Authorization", "")
    if header.startswith("Basic "):
        try:
            given = base64.b64decode(header[6:]).decode()
        except Exception:  # noqa: BLE001
            given = ""
        if hmac.compare_digest(given, cred):
            return None
    return Response("인증이 필요합니다.", 401, {"WWW-Authenticate": 'Basic realm="DBA Radar"'})


LOADING_HTML = """<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta http-equiv="refresh" content="5">
<title>DBA Radar</title><link rel="stylesheet" href="/static/style.css"></head>
<body><main style="padding:40px"><h1>DBA Radar</h1>
<p>처음 데이터를 수집하고 있습니다. 계정 {n}개 × 전체 리전을 조회하므로 1분 정도 걸립니다.</p>
<p class="muted small">이 화면은 5초마다 자동으로 새로고침되며, 수집이 끝나면 바로 표시됩니다. 이후에는 백그라운드에서 갱신하므로 기다리지 않습니다.</p>
</main></body></html>"""


@app.before_request
def wait_first_collect():
    """서버 시작 직후 캐시가 비어 있으면 요청을 붙잡지 않고 안내 화면을 보여준다."""
    if request.endpoint in (None, "static") or request.method != "GET" or app.config.get("DEMO"):
        return None
    s = core.SERVICE
    if s is not None and getattr(s, "_wake", None) and not s.ready:
        if request.path.startswith("/api/"):
            return {"error": "처음 데이터를 수집하는 중입니다. 잠시 후 다시 시도하세요."}, 503
        return Response(LOADING_HTML.format(n=len(s.accounts)), 200, {"Content-Type": "text/html; charset=utf-8"})
    return None


@app.post("/refresh")
def refresh():
    svc().request_refresh()
    nxt = request.form.get("next") or url_for("dashboard")
    return redirect(nxt if nxt.startswith("/") else url_for("dashboard"))
