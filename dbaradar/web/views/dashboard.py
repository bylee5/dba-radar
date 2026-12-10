"""대시보드 · 유지관리 · 권장사항 · 태그 · 변경 이력."""
from __future__ import annotations

from datetime import datetime, timezone

from flask import request

from ... import serverstatus
from ...checks import run_checks
from ...service import summarize
from ..context import AWS_DB_SUFFIXES, account_cloud, filters, fsnap, page, sel_cloud, top_level
from .. import core
from ..core import VERSION_RESULT, app, svc
from ..filters import days_until, status_class
from .aws_pages import denied_errors
from .network import NET_RAW, net_eval
from .versions import version_bg


@app.route("/")
def dashboard():
    snap = fsnap()
    never = sorted([g for g in snap["logs"] if not g["retention_days"]], key=lambda g: -(g["stored_bytes"] or 0))
    failed = [t for t in snap["dms"] if t["kind"] in ("task", "serverless") and status_class(t["status"]) == "bad"]
    no_domain = [d for d in snap["dbs"] if top_level(d) and not d["domains"]]
    orphan = [r for r in snap["records"] if not r["db_key"]
              and any(v.lower().endswith(AWS_DB_SUFFIXES) for v in r["values"])]
    accounts, regions = filters()
    recent = [c for c in svc().history.changes(days=7)
              if (not accounts or c["account"] in accounts) and (not regions or c["region"] in (regions + ["global"]))]
    maint30 = [m for m in snap["maint"] if (not accounts or m["account"] in accounts)
               and (not regions or m["region"] in regions)
               and any(x and days_until(x) is not None and days_until(x) <= 30
                       for x in (m["current_apply"], m["auto_applied_after"], m["forced_apply"]))]
    for m in maint30:
        m["due"] = min(x for x in (m["current_apply"], m["auto_applied_after"], m["forced_apply"]) if x)
    maint30.sort(key=lambda m: m["due"])
    active_recs = [r for r in snap["recs"] if r["status"] == "active" and (not accounts or r["account"] in accounts)
                   and (not regions or r["region"] in regions)]
    checks = run_checks(snap, svc().settings)
    keys = {d["key"] for d in snap["dbs"]}
    # 보안: 마지막 분석 결과를 쓰고, 없으면 백그라운드로 분석 (대시보드를 막지 않음)
    ver = VERSION_RESULT.get("data")
    if ver is None:
        version_bg()
    sec = None
    if ver:
        vrows = [r for r in ver["rows"] if r["key"] in keys]
        sec = {"urgent": [r for r in vrows if r["verdict"] == "urgent"],
               "upgrade": sum(1 for r in vrows if r["verdict"] == "upgrade"),
               "unknown": sum(1 for r in vrows if r["verdict"] == "unknown")}
    # 접속 검사: 이미 돌린 결과만 보여줌 (대시보드에서 DB 포트로 접속 시도하지 않음)
    net, net_todo = None, None
    if NET_RAW:
        evals = net_eval(snap)
        net = {"at": max(r["at"] for r in NET_RAW.values()), "locs": {e["loc"]["id"]: e["loc"]["name"] for e in evals}}
        net_todo = [r for e in evals for r in e["todo"]]
    s3_rows, fns = snap["s3"], snap["lambdas"]
    s3_public = sorted([b for b in s3_rows if b["public"] in ("public", "open")],
                       key=lambda b: (b["public"] != "public", -(b["size_bytes"] or 0)))
    fn_runtime = sorted([f for f in fns if f["runtime_status"] in ("deprecated", "ending")],
                        key=lambda f: (f["runtime_status"] != "deprecated", f["account"], f["name"]))
    fn_errors = sorted([f for f in fns if f.get("errors")], key=lambda f: -(f["errors"] or 0))
    alert_rows = []
    if core.NOTIFIER is not None and core.NOTIFIER.alerts:
        try:  # 알림 상태 (알림 설정이 있을 때만)
            alert_rows = core.NOTIFIER.status(svc().snapshot(), svc().history)
        except Exception:  # noqa: BLE001
            alert_rows = []
    # 서버 상태: 백그라운드로 마지막에 조회한 결과 (화면 필터 적용). 아직 없으면 None → '집계 중'
    srv = svc().status_last
    if srv:
        keys = {d["key"] for d in snap["dbs"]}
        srv = serverstatus.summary([t for t in srv["tiles"] if t["key"] in keys])
    return page("dashboard.html", snap=snap, summary=summarize(snap), never=never[:15], failed=failed, srv=srv,
                alert_rows=alert_rows,
                no_domain=no_domain, orphan=orphan, recent=recent, maint30=maint30, active_recs=active_recs,
                checks_high=[c for c in checks if c["severity"] == "high"],
                sec=sec, net=net, net_todo=net_todo, s3_public=s3_public, fn_runtime=fn_runtime, fn_errors=fn_errors,
                s3_total=sum(b["size_bytes"] or 0 for b in s3_rows),
                s3_denied=denied_errors(snap, "s3"), fn_denied=denied_errors(snap, "lambda"),
                vms=[d for d in snap["dbs"] if d["kind"] == "VM"])


REC_TYPES = {
    "old_minor_version": "마이너 버전이 오래됨", "enhanced_monitoring_off": "Enhanced Monitoring 꺼짐",
    "multi_az_instance": "단일 AZ 인스턴스", "performance_insights_off": "Performance Insights 꺼짐",
    "upscale_instance_iops_v2": "인스턴스 IOPS 부족", "storage_autoscaling_off": "스토리지 오토스케일링 꺼짐",
    "cluster_with_one_instance": "인스턴스 1개인 클러스터", "storage_encryption_off": "스토리지 미암호화",
    "backup_retention_low": "백업 보관 기간 짧음", "default_parameter_group": "기본 파라미터 그룹 사용",
    "auto_minor_version_upgrade_off": "자동 마이너 업그레이드 꺼짐", "deletion_protection_off": "삭제 방지 꺼짐",
}


@app.route("/maintenance")
def maintenance():
    snap = fsnap()
    accounts, regions = filters()
    maint = [m for m in snap["maint"] if (not accounts or m["account"] in accounts) and (not regions or m["region"] in regions)]

    def due(m):
        ds = [x for x in (m["current_apply"], m["auto_applied_after"], m["forced_apply"]) if x]
        return min(ds) if ds else datetime.max.replace(tzinfo=timezone.utc)
    for m in maint:
        m["due"] = due(m) if due(m).year < 9999 else None
    maint.sort(key=lambda m: (m["due"] is None, m["due"] or 0, m["account"], m["resource"]))
    windows = [d for d in snap["dbs"] if d["kind"] not in ("EC2", "VM") and d.get("cloud", "aws") == "aws"]
    return page("maintenance.html", snap=snap, maint=maint, windows=windows)


@app.route("/recommendations")
def recommendations():
    snap = fsnap()
    accounts, regions = filters()
    status = request.args.get("status", "active")
    recs = [r for r in snap["recs"] if (not accounts or r["account"] in accounts) and (not regions or r["region"] in regions)]
    status_counts = {}
    for r in recs:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
    recs = [r for r in recs if status == "all" or r["status"] == status]
    order = {"high": 0, "medium": 1, "low": 2, "informational": 3}
    recs.sort(key=lambda r: (order.get(r["severity"], 9), r["type"], r["account"], r["resource"]))
    checks = run_checks(snap, svc().settings)
    return page("recommendations.html", snap=snap, recs=recs, status=status, status_counts=status_counts,
                checks=checks, rec_types=REC_TYPES)


@app.route("/tags")
def tags():
    snap = fsnap()
    required = list((svc().settings.get("tags") or {}).get("required") or [])
    dbs = [d for d in snap["dbs"] if d["role"] == "cluster" or not d.get("cluster_id")]
    stats: dict[str, dict] = {}
    for d in dbs:
        for k, v in (d.get("tags") or {}).items():
            st = stats.setdefault(k, {"key": k, "count": 0, "values": {}})
            st["count"] += 1
            st["values"][v] = st["values"].get(v, 0) + 1
    for k in required:
        stats.setdefault(k, {"key": k, "count": 0, "values": {}})
    key_stats = sorted(stats.values(), key=lambda x: (x["key"] not in required, -x["count"], x["key"].lower()))
    cols = [k for k in request.args.getlist("key") if k] or (
        required + [x["key"] for x in key_stats if x["key"] not in required][:max(0, 8 - len(required))])
    missing = {d["key"]: [k for k in required if k not in (d.get("tags") or {})] for d in dbs}
    dbs.sort(key=lambda d: (not missing[d["key"]], d["account"], d["region"], d["label"]))
    return page("tags.html", snap=snap, dbs=dbs, key_stats=key_stats, cols=cols, required=required,
                n_missing=sum(1 for v in missing.values() if v))


@app.route("/changes")
def changes():
    snap = fsnap()
    accounts, regions = filters()
    days = request.args.get("days", "7")
    ctype, rtype = request.args.get("change", ""), request.args.get("rtype", "")
    rows = svc().history.changes(days=int(days) if days.isdigit() else None)
    cloud, acloud = sel_cloud(), account_cloud()
    rows = [c for c in rows if (not accounts or c["account"] in accounts)
            and (not regions or c["region"] in (regions + ["global"]))
            and (not cloud or acloud.get(c["account"], "aws") == cloud)]
    counts = {k: sum(1 for c in rows if c["change"] == k) for k in ("created", "deleted", "modified")}
    rtypes = sorted({(c["rtype"], c["type_label"]) for c in rows})
    rows = [c for c in rows if (not ctype or c["change"] == ctype) and (not rtype or c["rtype"] == rtype)]
    # 변경·삭제를 먼저, 그 안에서는 최신순 (신규는 권한 추가·첫 수집으로 한꺼번에 많이 생길 수 있어 뒤로)
    prio = {"modified": 0, "deleted": 1, "created": 2}
    rows.sort(key=lambda c: (prio.get(c["change"], 9), -c["ts"].timestamp()))
    live = set(snap["db_by_key"])
    return page("changes.html", snap=snap, rows=rows, counts=counts, rtypes=rtypes, days=days, ctype=ctype,
                rtype=rtype, live=live, baseline=svc().history.baseline_at())
