"""데이터 복제: AWS DMS · 알리바바 DTS 목록, DMS 작업 · 복제 인스턴스 상세, 지표 · 로그 오류 API."""
from __future__ import annotations

import json

from flask import abort, redirect, request, url_for

from ...aws import metrics as mx
from ...service import TTLCache
from .. import core
from ..context import METRIC_CACHE, RANGES, fsnap, hours_param, page, sel_cloud
from ..core import app, svc
from ..filters import status_class


def dms_task_rank(t):
    """복제 태스크 표시 순서: 오류 → 중지 → 전체 로드 100% 미만 → 나머지."""
    st = (t.get("status") or "").lower()
    if status_class(st) == "bad" or t.get("tables_errored") or t.get("last_failure"):
        return 0
    if st.startswith("stop"):
        return 1
    if t.get("progress") is not None and t["progress"] < 100:
        return 2
    return 3


def dts_rank(j):
    """DTS 작업 표시 순서: 실패 → 중지 → 전체 로드 100% 미만 → 나머지."""
    st = j.get("status_norm")
    if st == "failed" or j.get("error"):
        return 0
    if st == "stopped":
        return 1
    if j.get("progress") is not None and j["progress"] < 100:
        return 2
    return 3


@app.route("/replication")
def replication():
    """데이터 복제: AWS DMS + 알리바바 DTS 를 한 화면에 (src=dms|dts 로 한쪽만)."""
    snap = fsnap()
    s = svc()
    src = request.args.get("src", "")
    src = src if src in ("dms", "dts") else ""
    items = snap["dms"]
    delay_warn = int(((s.settings.get("alicloud") or {}).get("dts_delay_warn_seconds") or 60)) * 1000
    cloud = sel_cloud()
    show_dms = bool(s.accounts) and src != "dts" and cloud in ("", "aws")
    show_dts = bool(s.ali_accounts) and src != "dms" and cloud in ("", "ali")
    return page("replication.html", snap=snap, src=src, show_dms=show_dms, show_dts=show_dts,
                dms_instances=snap["dms_instances"],
                instances=[x for x in items if x["kind"] == "instance"],
                tasks=sorted([x for x in items if x["kind"] in ("task", "serverless")], key=dms_task_rank),
                endpoints=[x for x in items if x["kind"] == "endpoint"],
                jobs=sorted(snap.get("dts", []), key=dts_rank), delay_warn_ms=delay_warn)


@app.route("/dms")
def dms():  # 예전 주소 호환
    return redirect(url_for("replication", **{**request.args.to_dict(flat=False), "src": "dms"}))


@app.route("/dts")
def dts():  # 예전 주소 호환
    return redirect(url_for("replication", **{**request.args.to_dict(flat=False), "src": "dts"}))


@app.route("/dms/task")
def dms_task():
    a, region, arn = request.args.get("acct", ""), request.args.get("rgn", ""), request.args.get("arn", "")
    error, detail = None, {"task": {}, "table_stats": []}
    if arn:
        try:
            detail = svc().dms_task(a, region, arn)
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
    elif not request.args.get("rid"):
        abort(400)
    settings, log_group, log_stream = {}, None, None
    try:
        settings = json.loads(detail["task"].get("ReplicationTaskSettings") or "{}")
        lg = settings.get("Logging", {})
        log_group, log_stream = lg.get("CloudWatchLogGroup"), lg.get("CloudWatchLogStream")
    except ValueError:
        pass
    snap = svc().snapshot()
    rid = request.args.get("rid") or arn.rsplit(":", 1)[-1]
    t = snap["dms_task_by_res"].get((a, region, rid)) or {}
    inst_id = t.get("instance") or request.args.get("inst") or next((x["id"] for x in snap["dms_instances"] if x["account"] == a
                                         and x["region"] == region and rid in x["task_ids"]), None)
    if not log_group and inst_id:  # 설정을 못 읽어도 규칙대로 추정
        log_group, log_stream = f"dms-tasks-{inst_id}", f"dms-task-{rid}"
    name = detail["task"].get("ReplicationTaskIdentifier") or t.get("id")
    events, event_error = _events(a, region, "replication-task", name) if name else ([], None)
    return page("dms_task.html", acct=a, rgn=region, arn=arn, task=detail["task"], stats=detail["table_stats"],
                settings=settings, log_group=log_group, log_stream=log_stream, error=error,
                rid=rid, inst_id=inst_id, events=events, event_error=event_error, ranges=RANGES,
                tz_off=int(core.DISPLAY_TZ.utcoffset(None).total_seconds() // 60))


def _dms_task_names(snap, a, region, rids):
    """태스크 리소스 ID → 표시 이름 (DMS 권한이 없으면 ID 그대로)."""
    out = {}
    for rid in rids:
        t = snap["dms_task_by_res"].get((a, region, rid))
        out[rid] = t["id"] if t else rid
    return out


def _events(a, region, source_type, source_id):
    try:
        return svc().dms_events(a, region, source_type, source_id), None
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "AccessDenied" in msg or "not authorized" in msg:
            return [], "DMS 이벤트를 조회할 권한이 없습니다 (dms:DescribeEvents)."
        return [], f"{type(e).__name__}: {e}"


@app.route("/dms/instance")
def dms_instance():
    a, region, iid = request.args.get("acct", ""), request.args.get("rgn", ""), request.args.get("id", "")
    snap = svc().snapshot()
    it = next((x for x in snap["dms_instances"] if (x["account"], x["region"], x["id"]) == (a, region, iid)), None)
    if not it:
        abort(404)
    # 태스크 목록: API 태스크 + 지표에서 발견된 리소스 ID + 로그 스트림
    streams, stream_error = [], None
    if it["log_group"]:
        try:
            streams = svc().log_streams(a, region, it["log_group"]["name"])
        except Exception as e:  # noqa: BLE001
            stream_error = f"{type(e).__name__}: {e}"
    by_rid: dict = {}
    for t in it["tasks"]:
        by_rid[t["resource_id"]] = {"rid": t["resource_id"], "task": t, "metric": False, "stream": None}
    for rid in it["task_ids"]:
        by_rid.setdefault(rid, {"rid": rid, "task": snap["dms_task_by_res"].get((a, region, rid)),
                                "metric": False, "stream": None})["metric"] = True
    for st in streams:
        rid = st["name"].removeprefix("dms-task-")
        by_rid.setdefault(rid, {"rid": rid, "task": snap["dms_task_by_res"].get((a, region, rid)),
                                "metric": False, "stream": None})["stream"] = st
    tasks = sorted(by_rid.values(), key=lambda x: ((x["task"] or {}).get("id") or "~" + x["rid"]))
    events, event_error = _events(a, region, "replication-instance", iid)
    return page("dms_instance.html", snap=snap, it=it, tasks=tasks, events=events, event_error=event_error,
                stream_error=stream_error, ranges=RANGES, tz_off=int(core.DISPLAY_TZ.utcoffset(None).total_seconds() // 60))


@app.route("/api/dms-metrics")
def api_dms_metrics():
    a, region, iid = request.args.get("acct", ""), request.args.get("rgn", ""), request.args.get("id", "")
    rid = request.args.get("task", "")
    hours = hours_param()
    snap = svc().snapshot()
    it = next((x for x in snap["dms_instances"] if (x["account"], x["region"], x["id"]) == (a, region, iid)), None)
    if not it:
        abort(404)
    try:
        if rid:
            data = METRIC_CACHE.get(("dms-task", a, region, iid, rid, hours),
                                    lambda: mx.dms_task_charts(svc()._acct(a), region, iid, rid, hours))
        else:
            rids = sorted({t["resource_id"] for t in it["tasks"]} | set(it["task_ids"]))
            names = _dms_task_names(snap, a, region, rids)
            data = METRIC_CACHE.get(("dms-inst", a, region, iid, hours),
                                    lambda: mx.dms_instance_charts(svc()._acct(a), region, iid, names, hours))
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}, 502
    return data


DMS_ERR_PATTERN = '?"]E:" ?"]F:"'  # DMS 태스크 로그의 오류(E)·치명(F) 줄


DMS_ERR_LIMIT = 100


DMS_ERR_CACHE = TTLCache(300)


@app.route("/api/dms-log-errors")
def api_dms_log_errors():
    """DMS 태스크 로그에서 최근 24시간 오류(E)·치명(F) 줄 수 (DMS 목록의 '오류' 링크 표시용, 5분 캐시)."""
    a, region, group = request.args.get("acct", ""), request.args.get("rgn", ""), request.args.get("group", "")
    stream = request.args.get("stream") or None
    if not (a and region and group):
        abort(400)

    def load():
        ev = svc().log_events(a, region, group, stream, 1440, DMS_ERR_PATTERN, DMS_ERR_LIMIT)
        last = ev[0] if ev else None
        return {"count": len(ev), "more": len(ev) >= DMS_ERR_LIMIT,
                "last_ts": last["ts"] if last else None, "last_msg": last["message"][:300] if last else ""}
    try:
        return DMS_ERR_CACHE.get(("dms-log-err", a, region, group, stream), load, max_age=300)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "ResourceNotFound" in msg:
            return {"count": 0, "more": False, "missing": True}
        return {"error": f"{type(e).__name__}: {e}"}, 502
