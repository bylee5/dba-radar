"""알림 설정 화면.

  /settings/notify              알림 목록(상태 · 정책) · ＋ 알림 만들기 · Slack 대상 · 공통 설정 · 미리보기 · 반복 방지 기록
  /settings/notify/alert        알림 만들기 · 고치기 (항목: CloudWatch 지표 또는 데이터 수집 항목)
"""
from __future__ import annotations

import os

from flask import abort, redirect, request, url_for

from ...notify import catalog
from ...notify import config as notify_config
from ...notify import metrics as notify_metrics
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


def _back(msg: str, anchor: str = ""):
    return redirect(url_for("notify_settings", ok=msg) + (f"#{anchor}" if anchor else ""))


def repeat_label(h) -> str:
    try:
        return dict((float(k), t) for k, t in REPEAT_CHOICES).get(float(h), f"{h}시간")
    except (TypeError, ValueError):
        return "-"


def _common_ctx(n):
    return dict(n=n, editable=_editable(), repeat_label=repeat_label, csrf=form_token(PURPOSE), repeat_choices=REPEAT_CHOICES,
                mute_choices=MUTE_CHOICES, forever=FOREVER, now_ts=n.clock(), metrics_def=notify_metrics.METRICS,
                topics=catalog.DATA_TOPICS, severities=notify_config.SEVERITY_TEXT,
                basic_auth=bool(os.environ.get("DBARADAR_BASIC_AUTH")))


@app.route("/settings/notify")
def notify_settings(errors=None, form_conf=None, flash=None):
    n = _notifier()
    s = svc()
    snap = s.snapshot()
    conf = form_conf or n.conf
    try:
        preview = n.preview(snap, s.history)
    except Exception as e:  # noqa: BLE001
        preview = [{"route": "-", "error": f"{type(e).__name__}: {e}"}]
    try:
        metric_plan = n.metric_plan(snap.get("dbs") or [])
    except Exception:  # noqa: BLE001
        metric_plan = {}
    try:
        status_rows = n.status(snap, s.history)
    except Exception:  # noqa: BLE001
        status_rows = []
    qs, _, qe = (conf.get("quiet_hours") or "").partition("-")
    return page("notify_settings.html", **_common_ctx(n), conf=conf, quiet_start=qs, quiet_end=qe, errors=errors or [],
                intervals=notify_config.METRIC_INTERVALS, log_lines=notify_config.LOG_LINES, metric_plan=metric_plan,
                status_rows=status_rows, server_opts=lambda pid: n.server_options(pid, snap),
                flash=flash or request.args.get("ok", ""), preview=preview, meta=notify_config.meta(n.data_dir),
                env_set={r.get("webhook_env"): bool(os.environ.get(r.get("webhook_env") or "")) for r in conf.get("slack") or []},
                stores={r.name: r for r in n.all_routes},
                used_by={r.get("name"): [a.get("name") or a.get("id") for a in conf.get("alerts") or []
                                         if r.get("name") in (a.get("destinations") or [])] for r in conf.get("slack") or []},
                # 알림 항목 하나 음소거 (서버별 음소거 'pid@서버' 는 알림 목록에 따로 표시)
                alert_mutes=lambda r: [m for m in r.store.mutes(n.clock()) if "@" not in m["key"]])


# ---------------------------------------------------------------- 알림 만들기 · 고치기
def _alert_page(a: dict, errors=None, status: int = 200):
    n = _notifier()
    snap = svc().snapshot()
    try:
        # 이 알림을 더했을 때의 CloudWatch 비용 (같은 DB · 지표는 한 번만 조회하므로 겹쳐도 그대로)
        extra = [a] if a.get("source") == "metric" and isinstance(a.get("threshold"), (int, float)) else []
        plan = n.metric_plan(snap.get("dbs") or [], extra)
    except Exception:  # noqa: BLE001
        plan = {}
    qs, _, qe = (a.get("quiet_hours") or "").partition("-")
    body = page("notify_alert.html", **_common_ctx(n), a=a, errors=errors or [], is_new=not n.alert(a.get("id") or ""),
                windows=notify_config.METRIC_WINDOWS, metric_main=catalog.METRIC_MAIN, metric_more=catalog.METRIC_MORE,
                metric_defaults=catalog.METRIC_DEFAULTS, data_main=catalog.DATA_MAIN, data_more=catalog.DATA_MORE,
                db_kinds=catalog.DB_KINDS, metric_kinds=notify_metrics.TARGET_KINDS, accounts=svc().account_names(),
                routes=n.conf.get("slack") or [], item=catalog.item_of(a) if a.get("source") else "", plan=plan,
                qmode="inherit" if "quiet_hours" not in a else ("none" if not a.get("quiet_hours") else "custom"),
                q_start=qs, q_end=qe)
    return (body, status) if status != 200 else body


@app.route("/settings/notify/alert")
def notify_settings_alert():
    n = _notifier()
    aid = request.args.get("id", "")
    if aid:
        a = n.alert(aid) or next((x for x in n.conf.get("alerts") or [] if x.get("id") == aid), None)
        if a is None:
            return _back(f"알림 '{aid}' 을 찾지 못했습니다.")
        return _alert_page(dict(a))
    # 새 알림: ?item=metric:cpu 로 항목을 미리 고를 수 있음
    source, _, key = request.args.get("item", "").partition(":")
    routes = [r.get("name") for r in n.conf.get("slack") or [] if r.get("enabled", True) is not False]
    a = {"id": "", "enabled": True, "accounts": ["*"], "kinds": [], "destinations": routes[:1]}
    if source == "metric" and key in notify_metrics.METRICS:
        m = notify_metrics.METRICS[key]
        a.update(source="metric", metric=key, op=m["op"], threshold=catalog.METRIC_DEFAULTS.get(key, 80), minutes=10,
                 severity="warn")
    elif source == "data" and key in catalog.DATA_TOPICS:
        t = catalog.DATA_TOPICS[key]
        a.update(source="data", topic=key, min_severity="info",
                 options={**{k: list(v[2]) for k, v in (t.get("options") or {}).items()},
                          **{k: v[2] for k, v in (t.get("select") or {}).items()}})
    return _alert_page(a)


@app.post("/settings/notify/alert")
def notify_settings_alert_save():
    n = _notifier()
    _check_post()
    conf = n.conf
    a, errors = notify_config.alert_from_form(request.form, conf)
    if errors:
        return _alert_page(a, errors, 400)
    old = n.alert(a["id"]) if request.form.get("id") else None
    if old and catalog.item_of(old) != catalog.item_of(a):
        # 항목을 바꾸면 다른 알림 — 새 id 로 (예전 기록은 정리되고 새 기준점으로 시작)
        conf, _ = notify_config.delete_alert(conf, old["id"])
        a["id"] = notify_config.new_id(conf, a.get("metric") or a.get("topic") or "alert")
    n.reconfigure(notify_config.upsert_alert(conf, a), _who())
    verb = "고쳤습니다" if old else "만들었습니다"
    note = "" if old else " 다음 판정 때 지금 있는 문제는 기록만 하고, 이후 새로 생기거나 바뀐 것만 보냅니다."
    if not a["destinations"]:
        note += " 받는 곳(Slack 대상)이 없어 아직 보내지 않습니다 — 아래 'Slack 대상' 을 추가하세요."
    return _back(f"알림 '{a['name']}' 을 {verb}.{note}", "alerts")


@app.post("/settings/notify/alert/delete")
def notify_settings_alert_delete():
    n = _notifier()
    _check_post()
    aid = request.form.get("id", "")
    name = (n.alert(aid) or {}).get("name") or aid
    conf, ok = notify_config.delete_alert(n.conf, aid)
    if ok:
        n.reconfigure(conf, _who())
    return _back(f"알림 '{name}' 을 지웠습니다." if ok else "알림을 찾지 못했습니다.", "alerts")


@app.post("/settings/notify/alert/toggle")
def notify_settings_alert_toggle():
    n = _notifier()
    _check_post()
    aid, on = request.form.get("id", ""), request.form.get("on") == "1"
    conf, ok = notify_config.toggle_alert(n.conf, aid, on)
    if ok:
        n.reconfigure(conf, _who())
    name = (n.alert(aid) or {}).get("name") or aid
    return _back((f"알림 '{name}' 을 {'켰습니다' if on else '껐습니다'}." if ok else "알림을 찾지 못했습니다."), "alerts")


# ---------------------------------------------------------------- Slack 대상 · 공통 설정
@app.post("/settings/notify/destinations")
def notify_settings_destinations():
    n = _notifier()
    _check_post()
    conf, errors = notify_config.destinations_from_form(request.form, n.conf)
    if errors:
        return notify_settings(errors=errors, form_conf=conf), 400
    n.reconfigure(conf, _who())
    return _back("Slack 대상을 저장했습니다.", "dest")


@app.post("/settings/notify")
def notify_settings_save():
    """공통 설정 저장."""
    n = _notifier()
    _check_post()
    conf, errors = notify_config.common_from_form(request.form, n.conf)
    if errors:
        return notify_settings(errors=errors, form_conf=conf), 400
    n.reconfigure(conf, _who())
    return _back("공통 설정을 저장했습니다.", "common")


@app.post("/settings/notify/test")
def notify_settings_test():
    n = _notifier()
    _check_post()
    name = request.form.get("route", "")
    res = n.send_test(name)
    if not res:
        return _back(f"받는 곳 '{name}' 을 찾지 못했습니다. 먼저 저장하세요.", "dest")
    err = res[0]["error"]
    return _back(f"'{name}' 테스트 실패: {err}" if err else f"'{name}' 로 테스트 메시지를 보냈습니다.", "dest")


@app.post("/settings/notify/reset")
def notify_settings_reset():
    n = _notifier()
    _check_post()
    name = request.form.get("route", "")
    ok = n.reset(name)
    return _back(f"'{name}' 반복 방지 기록을 지웠습니다. 다음 판정 때 현재 문제를 기준점으로 다시 기록합니다."
                 if ok else f"받는 곳 '{name}' 을 찾지 못했습니다.")


# ---------------------------------------------------------------- 음소거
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
    return _back(f"'{title or key}' 을 {label} 동안 음소거했습니다." if ok else "음소거하지 못했습니다.")


@app.post("/settings/notify/unmute")
def notify_settings_unmute():
    n = _notifier()
    _check_post()
    ok = n.unmute(request.form.get("route", ""), request.form.get("key", ""))
    return _back("음소거를 해제했습니다." if ok else "해제하지 못했습니다.")


@app.post("/settings/notify/mute-server")
def notify_settings_mute_server():
    """알림 하나를 서버별로 음소거 (모든 받는 곳). 알림 목록의 [서버별 음소거] · 문제 목록의 [이 서버 음소거]."""
    n = _notifier()
    _check_post()
    item = request.form.get("ms_item", "")
    if item:
        pid, _, server = item.partition("@@")
    else:
        pid, server = request.form.get("ms_pid", ""), request.form.get("ms_server", "")
    if not pid or not server:
        return _back("음소거할 서버를 고르세요.", "alerts")
    hours = _hours(request.form.get("hours"))
    label = dict(n.server_options(pid, svc().snapshot())).get(server, server)
    cnt = n.mute_server("*", pid, server, hours, label, _who())
    name = n.alert_name(pid)
    msg = (f"'{name}' 알림을 {label} 에 대해 {dict(MUTE_CHOICES).get(hours, '')} 동안 음소거했습니다 (받는 곳 {cnt}개)."
           if cnt else "받는 곳(Slack 대상)이 없습니다. 먼저 추가하세요.")
    return _back(msg, "alerts")


@app.post("/settings/notify/unmute-server")
def notify_settings_unmute_server():
    n = _notifier()
    _check_post()
    pid, _, server = request.form.get("ums", "").partition("@@")
    n.unmute_server("*", pid, server)
    return _back("서버 음소거를 해제했습니다.", "alerts")


@app.post("/settings/notify/mute-route")
def notify_settings_mute_route():
    n = _notifier()
    _check_post()
    route, v = request.form.get("route", ""), request.form.get("hours", "")
    hours = None if v in ("", "off") else _hours(v)
    ok = n.mute_route(route, hours, _who())
    msg = (f"'{route}' 받는 곳 전체를 {dict(MUTE_CHOICES).get(hours, '')} 동안 음소거했습니다." if hours
           else f"'{route}' 받는 곳 음소거를 해제했습니다.")
    return _back(msg if ok else "받는 곳을 찾지 못했습니다.", "dest")


@app.post("/settings/notify/check-metrics")
def notify_settings_check_metrics():
    """지표 알림을 지금 점검 (기준을 새로 넘은 항목은 실제로 보냄)."""
    n = _notifier()
    _check_post()
    if not n.metrics_enabled:
        return _back("켜진 지표 알림(받는 곳 포함)이 없습니다.", "metrics")
    s = svc()
    res = n.run_metrics(s.snapshot(), s._acct)
    st = n.metric_status
    sent = sum(r.get("sent", 0) for r in res)
    msg = f"지표 점검 완료: 기준 초과 {len(st.get('alerts') or [])}건 · 보낸 알림 {sent}건"
    if st.get("errors"):
        msg += f" · 조회 오류 {len(st['errors'])}건 ({st['errors'][0][:120]})"
    return _back(msg, "metrics")


@app.post("/settings/notify/revert")
def notify_settings_revert():
    n = _notifier()
    _check_post()
    n.revert_to_config()
    return _back("사이트 설정을 지우고 config.yaml 의 notify: 설정으로 돌아갔습니다.")
