"""알림 설정 화면: 무엇을 알릴지 · 반복 주기 · 지표 임계값 규칙 · Slack 경로(웹훅 · 채널) · 음소거,
테스트 전송 · 미리보기 · 반복 방지 기록."""
from __future__ import annotations

import os

from flask import abort, redirect, request, url_for

from ...notify import config as notify_config
from ...notify import metrics as notify_metrics
from ...notify import policy as notify_policy
from ...notify.dedup import FOREVER, MUTE_CHOICES, REPEAT_CHOICES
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
    try:
        metric_plan = n.metric_plan(snap.get("dbs") or [])
    except Exception:  # noqa: BLE001
        metric_plan = {}
    try:
        status_rows = n.status(snap, s.history)
    except Exception:  # noqa: BLE001
        status_rows = []
    return page("notify_settings.html", n=n, conf=conf, quiet_start=qs, quiet_end=qe, errors=errors or [],
                rules=notify_config.rules_of(conf), metrics_def=notify_metrics.METRICS, target_kinds=notify_metrics.TARGET_KINDS,
                intervals=notify_config.METRIC_INTERVALS, windows=notify_config.METRIC_WINDOWS, log_lines=notify_config.LOG_LINES, repeat_choices=REPEAT_CHOICES,
                mute_choices=MUTE_CHOICES, forever=FOREVER, metric_plan=metric_plan, now_ts=n.clock(),
                status_rows=status_rows, pol_over=lambda pid: notify_policy.overrides(conf, pid),
                server_opts=lambda pid: n.server_options(pid, snap),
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


def _hours(v):
    if v == FOREVER:
        return FOREVER
    try:
        h = float(v)
    except (TypeError, ValueError):
        abort(400)
    if h not in [c for c, _ in MUTE_CHOICES if c != FOREVER]:
        abort(400)
    return h


@app.post("/settings/notify/mute")
def notify_settings_mute():
    n = _notifier()
    _check_post()
    route, key, title = request.form.get("route", ""), request.form.get("key", ""), request.form.get("title", "")[:200]
    hours = _hours(request.form.get("hours"))
    ok = bool(key) and n.mute(route, key, hours, title, _who())
    label = dict(MUTE_CHOICES).get(hours, "")
    return redirect(url_for("notify_settings", ok=(f"'{title or key}' 을 {label} 동안 음소거했습니다." if ok else "음소거하지 못했습니다.")))


@app.post("/settings/notify/unmute")
def notify_settings_unmute():
    n = _notifier()
    _check_post()
    ok = n.unmute(request.form.get("route", ""), request.form.get("key", ""))
    return redirect(url_for("notify_settings", ok=("음소거를 해제했습니다." if ok else "해제하지 못했습니다.")))


@app.post("/settings/notify/mute-server")
def notify_settings_mute_server():
    """알림 하나를 서버별로 음소거 (모든 경로). 상태 표의 [음소거] · 문제 목록의 [이 서버 음소거]."""
    n = _notifier()
    _check_post()
    item = request.form.get("ms_item", "")
    if item:
        pid, _, server = item.partition("@@")
    else:
        pid = request.form.get("ms_pid", "")
        server = request.form.get(f"ms_{notify_policy.form_id(pid)}_server", "")
    if not pid or not server:
        return redirect(url_for("notify_settings", ok="음소거할 서버를 고르세요.") + "#status")
    hours = _hours(request.form.get(f"ms_{notify_policy.form_id(pid)}_hours") or request.form.get("hours"))
    label = dict(n.server_options(pid, svc().snapshot())).get(server, server)
    cnt = n.mute_server("*", pid, server, hours, label, _who())
    name = n.alert_name(pid)
    msg = (f"'{name}' 알림을 {label} 에 대해 {dict(MUTE_CHOICES).get(hours, '')} 동안 음소거했습니다 (경로 {cnt}개)."
           if cnt else "알림 경로가 없습니다. 먼저 경로를 저장하세요.")
    return redirect(url_for("notify_settings", ok=msg) + "#status")


@app.post("/settings/notify/unmute-server")
def notify_settings_unmute_server():
    n = _notifier()
    _check_post()
    pid, _, server = request.form.get("ums", "").partition("@@")
    n.unmute_server("*", pid, server)
    return redirect(url_for("notify_settings", ok="서버 음소거를 해제했습니다.") + "#status")


@app.post("/settings/notify/mute-route")
def notify_settings_mute_route():
    n = _notifier()
    _check_post()
    route, v = request.form.get("route", ""), request.form.get("hours", "")
    hours = None if v in ("", "off") else _hours(v)
    ok = n.mute_route(route, hours, _who())
    msg = (f"'{route}' 경로 전체를 {dict(MUTE_CHOICES).get(hours, '')} 동안 음소거했습니다." if hours else f"'{route}' 경로 음소거를 해제했습니다.")
    return redirect(url_for("notify_settings", ok=msg if ok else "경로를 찾지 못했습니다."))


@app.post("/settings/notify/check-metrics")
def notify_settings_check_metrics():
    """지표 임계값을 지금 점검 (기준을 넘은 새 항목은 실제로 보냄)."""
    n = _notifier()
    _check_post()
    if not n.metrics_enabled:
        return redirect(url_for("notify_settings", ok="켜진 지표 규칙이나 '지표 임계값' 을 받는 경로가 없습니다."))
    s = svc()
    res = n.run_metrics(s.snapshot(), s._acct)
    st = n.metric_status
    sent = sum(r.get("sent", 0) for r in res)
    msg = f"지표 점검 완료: 기준 초과 {len(st.get('alerts') or [])}건 · 보낸 알림 {sent}건"
    if st.get("errors"):
        msg += f" · 조회 오류 {len(st['errors'])}건 ({st['errors'][0][:120]})"
    return redirect(url_for("notify_settings", ok=msg))


@app.post("/settings/notify/revert")
def notify_settings_revert():
    n = _notifier()
    _check_post()
    n.revert_to_config()
    return redirect(url_for("notify_settings", ok="사이트 설정을 지우고 config.yaml 의 notify: 설정으로 돌아갔습니다."))
