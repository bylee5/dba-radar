"""내부 도메인 · S3/OSS · Lambda/Function Compute · 로드밸런서 · 이벤트 · DB 로그 화면.

AWS(Route 53 · S3 · Lambda · ELB · CloudWatch)와 알리바바(PrivateZone · OSS · FC · CLB/ALB/NLB · DB 로그 API)를
같은 행 형식으로 함께 보여준다 (클라우드 필터로 나눠 보기)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import abort, request

from ... import alicloud, terms
from ..context import AWS_DB_SUFFIXES, fsnap, page, top_level
from ..core import app, svc
from ..filters import status_class


ALI_DB_SUFFIXES = (".rds.aliyuncs.com", ".polardb.rds.aliyuncs.com", ".mongodb.rds.aliyuncs.com")


@app.route("/domains")
def domains():
    snap = fsnap()
    show = request.args.get("show", "all")
    records = snap["records"]
    if show == "matched":
        records = [r for r in records if r["db_key"]]
    elif show == "unmatched":
        records = [r for r in records if not r["db_key"]]
    db_rows = [d for d in snap["dbs"] if (top_level(d) or d["domains"]) and terms.cloud_of(d) in ("aws", "ali")]  # Route 53 · PrivateZone
    no_dom = {(d["account"], d["region"], d["id"]) for d in db_rows if top_level(d) and not d["domains"]}
    # 내부 도메인이 있는 DB 먼저 (클러스터 멤버는 클러스터와 같은 묶음으로 따라감, 안정 정렬)
    db_rows.sort(key=lambda d: (d["account"], d["region"], d.get("cluster_id") or d["id"]) in no_dom)
    orphan = [r for r in snap["records"] if not r["db_key"]
              and any(v.lower().endswith(AWS_DB_SUFFIXES + ALI_DB_SUFFIXES) for v in r["values"])]
    return page("domains.html", snap=snap, records=records, db_rows=db_rows, zones=snap["zones"], show=show,
                n_no_domain=len(no_dom), n_orphan=len(orphan),
                n_public=sum(1 for z in snap["zones"] if not z["private"]))


def denied_errors(snap, dataset):
    """해당 데이터셋의 권한 없음 오류를 계정별 한 줄로."""
    out: dict = {}
    for e in snap["errors"]:
        if e["dataset"] == dataset and ("AccessDenied" in e["error"] or "CachedDenied" in e["error"]
                                        or "not authorized" in e["error"]):
            out.setdefault(e["account"], e["error"][:200])
    return sorted(out.items())


@app.route("/s3")
def s3():
    snap = fsnap()
    show = request.args.get("show", "")
    rows = snap["s3"]
    flags = {
        "public": [b for b in rows if b["public"] in ("public", "open")],
        "nover": [b for b in rows if b["versioning"] not in ("Enabled", None)],
        "nolc": [b for b in rows if b["lifecycle_rules"] == 0],
        "denied": [b for b in rows if b["denied"]],
    }
    shown = flags.get(show, rows)
    risk = {"public": 0, "open": 1}
    shown = sorted(shown, key=lambda b: (risk.get(b["public"], 2), b["versioning"] in ("Enabled", None),
                                         b["account"], -(b["size_bytes"] or 0)))
    total = sum(b["size_bytes"] or 0 for b in rows)
    by_acct: dict = {}
    for b in rows:
        x = by_acct.setdefault(b["account"], {"n": 0, "bytes": 0, "objects": 0})
        x["n"] += 1
        x["bytes"] += b["size_bytes"] or 0
        x["objects"] += b["objects"] or 0
    return page("s3.html", snap=snap, rows=shown, all_rows=rows, flags={k: len(v) for k, v in flags.items()},
                show=show, total=total, by_acct=sorted(by_acct.items()), denied=denied_errors(snap, "s3"))


@app.route("/lambda")
def lambdas():
    snap = fsnap()
    show = request.args.get("show", "")
    rows = snap["lambdas"]
    flags = {
        "db": [f for f in rows if f["db_links"]],
        "deprecated": [f for f in rows if f["runtime_status"] == "deprecated"],
        "ending": [f for f in rows if f["runtime_status"] == "ending"],
        "errors": [f for f in rows if f.get("errors")],
        "nolog": [f for f in rows if f["log_exists"] and not f["log_retention"]],
        "vpc": [f for f in rows if f["vpc_id"]],
    }
    rt_rank = {"deprecated": 0, "ending": 1}
    shown = sorted(flags.get(show, rows), key=lambda f: (rt_rank.get(f["runtime_status"], 2), not f.get("errors"),
                                                         f["account"], f["region"], f["name"]))
    runtimes: dict = {}
    for f in rows:
        runtimes.setdefault(f["runtime"], [0, f["runtime_status"]])[0] += 1
    return page("lambda.html", snap=snap, rows=shown, flags={k: len(v) for k, v in flags.items()}, show=show,
                total=len(rows), runtimes=[(rt, n, st) for rt, (n, st) in sorted(runtimes.items(), key=lambda x: -x[1][0])],
                denied=denied_errors(snap, "lambda"))


@app.route("/elb")
def elb():
    snap = fsnap()
    show = request.args.get("show", "db")
    rows = snap["elbs"] if show == "all" else [x for x in snap["elbs"] if x["db_targets"]]
    def unhealthy(x):
        return any(status_class(t["health"]) == "bad" for t in x["db_targets"])
    rows = sorted(rows, key=lambda x: (not unhealthy(x), x["scheme"] != "internet-facing",
                                       x["account"], x["region"], x["lb_name"], x["tg_name"] or ""))
    n_lb = len({(x["account"], x["region"], x["lb_name"]) for x in snap["elbs"] if x["db_targets"]})
    n_db = len({t["db_key"] for x in snap["elbs"] for t in x["db_targets"]})
    db_lbs = [x for x in snap["elbs"] if x["db_targets"]]
    return page("elb.html", snap=snap, rows=rows, show=show, n_lb=n_lb, n_db=n_db,
                n_public=len({(x["account"], x["lb_name"]) for x in db_lbs if x["scheme"] == "internet-facing"}),
                n_unhealthy=sum(1 for x in db_lbs for t in x["db_targets"] if status_class(t["health"]) == "bad"),
                n_all=len({(x["account"], x["region"], x["lb_name"]) for x in snap["elbs"]}))


BAD_CATS = ["failure", "deletion", "low storage", "read replica", "security"]


WARN_CATS = ["failover", "availability", "recovery", "restoration", "maintenance", "configuration change", "scheduled"]


@app.route("/events")
def events():
    snap = fsnap()
    tab = request.args.get("tab", "events")
    kind = request.args.get("kind", "")
    stype = request.args.get("stype", "")
    hide_snap = request.args.get("snap") != "show"
    try:
        days = int(request.args.get("days", 7))
    except ValueError:
        days = 7
    days = days if days in (1, 3, 7, 14) else 7
    since = datetime.now(timezone.utc) - timedelta(days=days)
    evs = [e for e in snap["events"] if (e["date"] is None or e["date"] >= since)
           and (not kind or e["kind"] == kind) and (not stype or e["source_type"] == stype)
           and not (hide_snap and e["source_type"] in ("db-snapshot", "db-cluster-snapshot") and not stype)]
    cat_counts: dict[str, int] = {}
    for e in evs:
        for c in e["categories"]:
            cat_counts[c] = cat_counts.get(c, 0) + 1
    by_key = {d["key"]: d for d in snap["dbs"]}
    uncovered = []
    for d in snap["dbs"]:
        if d["kind"] in ("EC2", "VM") or d.get("cloud") == "ali" or d["subs"]:
            continue
        parent = next((x for x in snap["dbs"] if d.get("cluster_id") and x["role"] == "cluster"
                       and x["id"] == d["cluster_id"] and x["account"] == d["account"] and x["region"] == d["region"]), None)
        if parent and parent["subs"]:
            continue
        uncovered.append(d)
    # 권한 없음 안내: 서비스·권한별 한 줄로 묶음 (탭에 해당하는 것만)
    want = ("이벤트",) if tab == "events" else ("이벤트 구독", "EventBridge 규칙")
    grouped: dict = {}
    for x in snap["denied"]:
        if x["what"] in want:
            g = grouped.setdefault((x["service"], x["what"], x["action"]), {})
            g.setdefault(x["account"], set()).add(x["region"])
    denied = [{"service": k[0], "what": k[1], "action": k[2],
               "accounts": [f"{a} ({len(r)}개 리전)" for a, r in sorted(v.items())]} for k, v in grouped.items()]
    return page("events.html", snap=snap, tab=tab, kind=kind, stype=stype, days=days, hide_snap=hide_snap,
                events=evs[:5000], kinds=sorted({e["kind"] for e in snap["events"]}),
                stypes=sorted({e["source_type"] for e in snap["events"]}),
                cat_counts=sorted(cat_counts.items(), key=lambda x: -x[1]), subs=snap["subs"], denied=denied,
                uncovered=uncovered, BAD_CATS=BAD_CATS, WARN_CATS=WARN_CATS, by_key=by_key)


@app.route("/logs")
def logs():
    snap = fsnap()
    source = request.args.get("source", "")
    groups = sorted([g for g in snap["logs"] if not source or g["source"] == source],
                    key=lambda g: (g["account"], g["region"], g["name"]))
    sources = sorted({g["source"] for g in snap["logs"]})
    no_logs = [d for d in snap["dbs"] if top_level(d) and terms.cloud_of(d) == "aws"
               and not d["log_exports"] and not d["log_groups"]]  # CloudWatch 는 AWS DB 만
    view = request.args.get("view", "db")
    # DB 별 묶음: DB 에 연결된 그룹은 DB 키로, 연결 안 된 그룹은 출처+식별자로 묶음
    by_db: dict = {}
    for g in groups:
        k = g.get("db_key") or (g["account"], g["region"], g["source"], g.get("db_id") or g["name"])
        r = by_db.setdefault(k, {"account": g["account"], "region": g["region"], "source": g["source"],
                                 "db_key": g.get("db_key"), "label": g.get("db_label") or g.get("db_id") or g["name"],
                                 "groups": []})
        r["groups"].append(g)
    db_rows = []
    for r in by_db.values():
        r["groups"].sort(key=lambda g: (g["log_type"] or "", g["name"]))
        days = [g["retention_days"] for g in r["groups"]]
        r["never"] = sum(1 for d in days if not d)
        kept = sorted({d for d in days if d})
        r["retention"] = kept
        r["bytes"] = sum(g["stored_bytes"] or 0 for g in r["groups"])
        r["db"] = snap["db_by_key"].get(r["db_key"]) if r["db_key"] else None
        db_rows.append(r)
    db_rows.sort(key=lambda r: (not r["never"], r["account"], r["region"], r["source"], r["label"]))
    ali_dbs = [d for d in snap["dbs"] if top_level(d) and alicloud.dblogs.kinds(d)]
    return page("logs.html", snap=snap, groups=groups, sources=sources, source=source, no_logs=no_logs,
                view=view, db_rows=db_rows, ali_dbs=ali_dbs)


ALI_LOG_RANGES = [(60, "1시간"), (360, "6시간"), (1440, "24시간"), (4320, "3일"), (10080, "7일")]
ALI_LOG_LIMIT = 500


@app.route("/logs/ali")
def ali_log_view():
    """알리바바 DB 로그 (오류 · 슬로 쿼리) — DB 제품 API 로 실시간 조회."""
    snap = svc().snapshot()
    d = snap["db_by_key"].get(request.args.get("key", ""))
    if not d or not alicloud.dblogs.kinds(d):
        abort(404)
    kinds = alicloud.dblogs.kinds(d)
    log_type = request.args.get("type", kinds[0])
    if log_type not in kinds:
        log_type = kinds[0]
    try:
        minutes = int(request.args.get("minutes", 60))
    except ValueError:
        minutes = 60
    minutes = minutes if minutes in dict(ALI_LOG_RANGES) else 60
    error, events = None, []
    try:
        events = svc().ali_log_events(d, log_type, minutes, ALI_LOG_LIMIT)
    except alicloud.AliError as e:
        apis = {("AliRDS", "error"): "rds:DescribeErrorLogs", ("AliRDS", "slow"): "rds:DescribeSlowLogRecords",
                ("PolarDB", "slow"): "polardb:DescribeSlowLogRecords", ("AliMongo", "error"): "dds:DescribeErrorRecords",
                ("AliMongo", "slow"): "dds:DescribeSlowLogRecords"}
        error = (f"권한 없음 — RAM 읽기 권한 {apis.get((d['kind'], log_type), '')} 이(가) 필요합니다 ({e.code})"
                 if e.denied else f"{e.code}: {e.message}"[:300])
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {e}"[:300]
    types = [(k, t) for k, t in (("error", "오류 로그"), ("slow", "슬로 쿼리")) if k in kinds]
    return page("ali_log_view.html", d=d, log_type=log_type, minutes=minutes, ranges=ALI_LOG_RANGES, types=types,
                events=events, error=error, limit=ALI_LOG_LIMIT)


# 로그 강조 키워드 (대소문자 무시, 단어 단위). config.yaml 의 logs.highlight.error / warn 으로 교체 가능
LOG_ERROR_WORDS = ["error", "errors", "err", "fatal", "panic", "critical", "fail", "failed", "failure", "fails",
                   "exception", "exceptions", "denied", "refused", "deadlock", "corrupt", "corrupted", "corruption",
                   "crash", "crashed", "killed", "out of memory", "oom", "timeout", "timed out", "unable to",
                   "cannot", "could not", "not allowed", "too many connections"]


LOG_WARN_WORDS = ["warning", "warnings", "warn", "aborted", "abort", "deprecated", "retry", "retrying",
                  "lock wait", "slow", "throttled", "throttling", "lost connection", "disconnected", "terminated",
                  "restart", "restarting", "shutdown"]


# 주요 이벤트(정보): 상태 변화·진행 상황을 알려주는 문구
LOG_INFO_WORDS = ["ready for connections", "shutdown complete", "started", "starting", "stopped", "checkpoint complete",
                  "failover", "promoted", "recovery complete", "connected"]


# DMS 태스크 로그 전용: 태스크 수명 주기, 전체 로드/CDC 진행, 지연
DMS_INFO_WORDS = ["Task is running", "Task Server Log", "Start Task", "Starting task", "Task stopped", "stop reason",
                  "Stopping task", "Task is stopping", "Full load", "Load finished for table", "Unload finished for table", "Load is finished",
                  "finished full load", "All tables loaded", "Not all tables are loaded", "Start loading table",
                  "Table loaded", "Starting CDC", "Starting replication", "start from position", "Position to start from",
                  "Resume", "Resuming", "switched to CDC", "cached changes", "Reached end of", "latency",
                  "Going to connect", "Connected to", "reconnect", "Reconnecting", "binlog", "LSN", "checkpoint",
                  "Recoverable error", "Fatal error", "Last Error", "Table error"]


DMS_WARN_WORDS = ["suspended", "paused", "exceeded", "swap", "memory limit", "falling behind"]


@app.route("/logs/view")
def log_view():
    a, region, group = request.args.get("acct", ""), request.args.get("rgn", ""), request.args.get("group", "")
    if not (a and region and group):
        abort(400)
    stream = request.args.get("stream") or None
    minutes = max(1, min(int(request.args.get("minutes", 60) or 60), 60 * 24 * 30))
    # at: 특정 시각(epoch ms) 전후 로그 (예: DMS 태스크 오류 시각). before/after 는 분 단위
    try:
        at = int(request.args.get("at") or 0) or None
        before = max(1, min(int(request.args.get("before", 10) or 10), 60 * 24))
        after = max(1, min(int(request.args.get("after", 5) or 5), 60 * 24))
    except ValueError:
        at, before, after = None, 10, 5
    win = (at - before * 60000, at + after * 60000) if at else (None, None)
    pattern = request.args.get("q", "")
    limit = max(10, min(int(request.args.get("limit", 200) or 200), 5000))
    error, streams, events = None, [], []
    try:
        streams = svc().log_streams(a, region, group)
        events = svc().log_events(a, region, group, stream, minutes, pattern, limit, *win)
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {e}"
    snap = svc().snapshot()
    meta = next((g for g in snap["logs"] if g["account"] == a and g["region"] == region and g["name"] == group), None)
    stream_labels = {}
    if meta and meta["source"] == "DMS":
        for st in streams:
            t = snap["dms_task_by_res"].get((a, region, st["name"].removeprefix("dms-task-")))
            if t:
                stream_labels[st["name"]] = t["id"]
    hl = (svc().settings.get("logs") or {}).get("highlight") or {}
    is_dms = group.startswith(("dms-tasks-", "dms-serverless-"))
    log_keywords = {"error": hl.get("error") or LOG_ERROR_WORDS,
                    "warn": hl.get("warn") or (LOG_WARN_WORDS + DMS_WARN_WORDS if is_dms else LOG_WARN_WORDS),
                    "info": hl.get("info") or (DMS_INFO_WORDS + LOG_INFO_WORDS if is_dms else LOG_INFO_WORDS),
                    "profile": "dms" if is_dms else ""}
    return page("log_view.html", acct=a, rgn=region, group=group, stream=stream, minutes=minutes, pattern=pattern,
                at=at, before=before, after=after,
                at_time=datetime.fromtimestamp(at / 1000, tz=timezone.utc) if at else None,
                log_keywords=log_keywords,
                limit=limit, streams=streams, events=events, error=error, meta=meta, stream_labels=stream_labels,
                db=snap["db_by_key"].get(meta["db_key"]) if meta and meta.get("db_key") else None)
