"""알림 설정 화면: 무엇을 알릴지 · 반복 방지 규칙 · Slack 경로, 테스트 전송 · 미리보기 · 반복 방지 기록."""
from __future__ import annotations

import os

from flask import abort, redirect, request, url_for

from ...notify import config as notify_config
from .. import core
from ..context import page
from ..core import app, form_token, form_token_ok, svc

PURPOSE = "notify-settings"


def _notifier():
    n = core.NOTIFIER
    if n is None:
        abort(404)
    return n


def _editable() -> bool:
    """config.yaml 의 notify.web_edit: false 면 화면에서는 보기만."""
    return (svc().settings.get("notify") or {}).get("web_edit", True) is not False


def _check_post():
    if not _editable():
        abort(403)
    if not form_token_ok(PURPOSE, request.form.get("csrf")):
        abort(400, "화면이 오래되었습니다. 새로고침 후 다시 시도하세요.")


def _who() -> str:
    auth = request.authorization
    return (auth.username if auth and auth.username else "") or (request.remote_addr or "")


@app.route("/settings/notify")
def notify_settings(errors=None, form_conf=None, flash=None):
    n = _notifier()
    s = svc()
    snap = s.snapshot()
    try:
        preview = n.preview(snap, s.history)
    except Exception as e:  # noqa: BLE001
        preview = [{"route": "-", "error": f"{type(e).__name__}: {e}"}]
    conf = form_conf or n.conf
    qs, _, qe = (conf.get("quiet_hours") or "").partition("-")
    accounts = s.account_names()
    return page("notify_settings.html", n=n, conf=conf, quiet_start=qs, quiet_end=qe, errors=errors or [],
                flash=flash or request.args.get("ok", ""), preview=preview, editable=_editable(),
                csrf=form_token(PURPOSE), events=notify_config.EVENT_TEXT, severities=notify_config.SEVERITY_TEXT,
                meta=notify_config.meta(n.data_dir), basic_auth=bool(os.environ.get("DBARADAR_BASIC_AUTH")),
                accounts=accounts, env_set={r.get("webhook_env"): bool(os.environ.get(r.get("webhook_env") or ""))
                                                                       for r in conf.get("slack") or []},
                stores={r.name: r for r in n.all_routes})


@app.post("/settings/notify")
def notify_settings_save():
    n = _notifier()
    _check_post()
    conf, errors = notify_config.from_form(request.form)
    if errors:
        return notify_settings(errors=errors, form_conf=conf), 400
    n.reconfigure(conf, _who())
    return redirect(url_for("notify_settings", ok="저장했습니다. 다음 수집부터 적용됩니다."))


@app.post("/settings/notify/test")
def notify_settings_test():
    n = _notifier()
    _check_post()
    name = request.form.get("route", "")
    res = n.send_test(name)
    if not res:
        return redirect(url_for("notify_settings", ok=f"경로 '{name}' 을 찾지 못했습니다. 먼저 저장하세요."))
    err = res[0]["error"]
    return redirect(url_for("notify_settings", ok=(f"'{name}' 테스트 실패: {err}" if err else f"'{name}' 로 테스트 메시지를 보냈습니다.")))


@app.post("/settings/notify/reset")
def notify_settings_reset():
    n = _notifier()
    _check_post()
    name = request.form.get("route", "")
    ok = n.reset(name)
    return redirect(url_for("notify_settings", ok=(f"'{name}' 반복 방지 기록을 지웠습니다. 다음 수집 때 현재 문제를 기준점으로 다시 기록합니다."
                                                 if ok else f"경로 '{name}' 을 찾지 못했습니다.")))


@app.post("/settings/notify/revert")
def notify_settings_revert():
    n = _notifier()
    _check_post()
    n.revert_to_config()
    return redirect(url_for("notify_settings", ok="사이트 설정을 지우고 config.yaml 의 notify: 설정으로 돌아갔습니다."))
