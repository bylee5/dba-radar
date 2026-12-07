"""감사 로그 훅: 모든 요청(조회 GET · 변경 POST · 인증 실패 포함)을 core.AUDIT 에 남긴다.

auth 보다 먼저 import 해야 한다 — before_request 는 등록 순서대로 실행되고, Basic 인증이 401 을 돌려주면
뒤의 before_request 는 건너뛰기 때문 (after_request 는 401 응답에도 실행된다).
"""
from __future__ import annotations

import time

from flask import g, request

from ..audit import mask_form
from . import core
from .core import app


@app.before_request
def audit_start():
    g.audit_t0 = time.perf_counter()


@app.after_request
def audit_record(resp):
    a = core.AUDIT
    if a is None or a.skip(request.path, request.method):
        return resp
    try:
        t0 = g.get("audit_t0")
        form = ""
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            form = mask_form(request.form)
            files = [f"{k}={f.filename}" for k, f in request.files.items(multi=True) if f and f.filename]
            if files:
                form = " · ".join(x for x in (form, "파일: " + ", ".join(files)) if x)
        a.record(ip=a.client_ip(request.remote_addr, request.headers.get("X-Forwarded-For")),
                 method=request.method, path=request.full_path.rstrip("?"), endpoint=request.endpoint,
                 status=resp.status_code, ms=int((time.perf_counter() - t0) * 1000) if t0 else None,
                 form=form, agent=request.headers.get("User-Agent", ""))
    except Exception as e:  # noqa: BLE001  기록 실패가 응답을 막지 않도록
        a.error = str(e)
    return resp
