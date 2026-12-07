"""사람 찾기: HR API · Slack 프로필(이름 · 메일 · LDAP · 부서 · 직책 · 전화 · 자리 · 휴가 · 회의 · DM) · 입사 · 퇴사."""
from __future__ import annotations

from flask import abort, redirect, request, url_for

from ...people import HrApiError, SlackApiError
from .. import core
from ..context import page
from ..core import app, form_token, form_token_ok

PURPOSE = "people"


def _dir():
    d = core.PEOPLE
    if d is None:
        abort(404)
    return d


@app.route("/people")
def people():
    d = _dir()
    q, filt = request.args.get("q", "").strip(), request.args.get("f", "")
    filt = filt if filt in dict(d.filters) else ""
    return page("people.html", d=d, q=q, filt=filt, filters=d.filters, rows=d.people(q, filt) if d.enabled else [],
                counts=d.counts() if d.enabled else {}, changes=d.changes(30) if d.enabled else [],
                has_token=bool(d.token) or app.config.get("DEMO"), csrf=form_token(PURPOSE), msg=request.args.get("ok", ""))


@app.route("/people/view")
def person():
    d = _dir()
    p, err = d.get(request.args.get("id", ""))
    if not p:
        abort(404)
    keys = {k for k in (p["key"], p["slack_id"], "hr:" + p["hr_id"] if p["hr_id"] else "") if k}
    hist = [c for c in d.changes(3650) if (c.get("key") or c["slack_id"]) in keys]
    return page("person.html", d=d, p=p, err=err, hist=hist)


@app.post("/people/sync")
def people_sync():
    d = _dir()
    if not form_token_ok(PURPOSE, request.form.get("csrf")):
        abort(400, "화면이 오래되었습니다. 새로고침 후 다시 시도하세요.")
    try:
        r = d.sync()
        parts = []
        for src, name in (("hr", "HR"), ("slack", "Slack")):
            s = r.get(src)
            if s:
                parts.append(f"{name} {s['total']}명" + "".join(
                    f" · {t} {s[k]}명" for k, t in (("joined", "신규"), ("left", "퇴사"), ("reactivated", "다시 활성")) if s[k]))
        errs = [e for e in (d.hr_error and f"HR 실패 — {d.hr_error}", d.slack_on and d.error and f"Slack 실패 — {d.error}") if e]
        msg = "받았습니다: " + " / ".join(parts) + ("" if not errs else " (" + " / ".join(errs) + ")")
    except (SlackApiError, HrApiError) as e:
        msg = f"조회 실패 — {e}"
    return redirect(url_for("people", ok=msg))
