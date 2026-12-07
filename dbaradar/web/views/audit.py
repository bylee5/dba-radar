"""감사 로그 화면: 누가(IP) 언제 어떤 화면을 보고 무엇을 바꿨는지, CSV 내려받기."""
from __future__ import annotations

import csv
import io
from datetime import datetime

from flask import Response, abort, request

from .. import core
from ..context import page
from ..core import app

DAYS = [("1", "1일"), ("7", "7일"), ("30", "30일"), ("180", "180일")]
METHODS = [("", "전체"), ("GET", "조회"), ("POST", "변경")]
STATUSES = [("", "전체"), ("error", "오류(4xx·5xx)"), ("denied", "인증 실패")]
CSV_LIMIT = 100_000


def _log():
    a = core.AUDIT
    if a is None:
        abort(404)
    return a


def _params():
    days = request.args.get("days", "7")
    days = days if days in dict(DAYS) else "7"
    method = request.args.get("method", "")
    method = method if method in dict(METHODS) else ""
    status = request.args.get("status", "")
    status = status if status in dict(STATUSES) else ""
    return {"days": days, "ip": request.args.get("ip", "").strip() or None, "method": method or None,
            "q": request.args.get("q", "").strip() or None, "status": status or None}


def fmt_at(v) -> str:
    return datetime.fromtimestamp(float(v), core.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")


@app.route("/audit")
def audit():
    a = _log()
    p = _params()
    return page("audit.html", a=a, p=p, rows=a.query(**p, limit=1000), sm=a.summary(**p), fmt_at=fmt_at,
                days_opts=DAYS, method_opts=METHODS, status_opts=STATUSES)


@app.route("/audit.csv")
def audit_csv():
    a = _log()
    p = _params()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["시각", "IP", "방식", "주소", "화면", "응답", "소요(ms)", "폼 값", "브라우저"])
    for r in a.query(**p, limit=CSV_LIMIT):
        w.writerow([fmt_at(r["at"]), r["ip"], r["method"], r["path"], r["endpoint"], r["status"],
                    "" if r["ms"] is None else r["ms"], r["form"], r["agent"]])
    name = f"audit-{datetime.now(core.DISPLAY_TZ):%Y%m%d-%H%M}.csv"
    return Response("﻿" + buf.getvalue(), 200,  # BOM: 엑셀에서 한글이 깨지지 않도록
                    {"Content-Type": "text/csv; charset=utf-8", "Content-Disposition": f'attachment; filename="{name}"'})
