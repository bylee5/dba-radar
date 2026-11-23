"""DB 인벤토리 · DB 상세 · 지표(차트 API · 지표 비교)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from flask import abort, request

from ...aws import metrics as mx
from ...checks import run_checks
from .. import core
from ..context import METRIC_CACHE, RANGES, fsnap, hours_param, page
from ..core import VERSION_RESULT, app, svc
from .aws_pages import BAD_CATS, WARN_CATS
from .dashboard import REC_TYPES
from .network import NET_RAW, net_eval


# 엔진 계열 (RDS·Aurora·EC2 설치형을 엔진 기준으로 묶어서 보기)
ENGINE_FAMILIES = [("MySQL", ("mysql", "aurora-mysql", "aurora")), ("MariaDB", ("maria",)),
                   ("PostgreSQL", ("postgres", "aurora-postgresql")), ("Oracle", ("oracle",)),
                   ("SQL Server", ("sqlserver", "mssql")), ("MongoDB / DocDB", ("docdb", "mongo")),
                   ("Neptune", ("neptune",))]


def engine_family(engine: str) -> str:
    e = (engine or "").lower()
    if e.startswith("aurora-postgresql") or "postgres" in e:
        return "PostgreSQL"
    if "maria" in e:
        return "MariaDB"
    for name, keys in ENGINE_FAMILIES:
        if any(k in e for k in keys):
            return name
    return "알 수 없음"


@app.route("/inventory")
def inventory():
    snap = fsnap()
    kind = request.args.get("kind", "")
    engine = request.args.get("engine", "")
    # 유형: 개별 제품(RDS · ECS …) 또는 묶음 — 관리형(managed) / 서버 설치형(selfhosted: EC2 · ECS · VM)
    selfhosted = ("EC2", "ECS", "VM")
    base = [d for d in snap["dbs"] if not kind or d["kind"] == kind
            or (kind == "selfhosted" and d["kind"] in selfhosted) or (kind == "managed" and d["kind"] not in selfhosted)]
    for d in snap["dbs"]:
        d["engine_family"] = engine_family(d.get("engine"))
        # 한 서버(VM 등)에 DB 포트가 여러 개 열려 있으면 각 엔진 탭에 모두 포함
        d["engine_families"] = list(dict.fromkeys([d["engine_family"]] + [
            engine_family(x.get("engine")) for x in d.get("extra_engines") or [] if x.get("engine") != "unknown"]))
    # 클러스터 행은 멤버 수와 함께 세지 않도록 DB 수는 클러스터 + 단독 인스턴스 기준
    fam_counts: dict = {}
    for d in base:
        if d["role"] == "cluster" or not d.get("cluster_id"):
            for f in d["engine_families"]:
                fam_counts[f] = fam_counts.get(f, 0) + 1
    order = [n for n, _ in ENGINE_FAMILIES] + ["알 수 없음"]
    families = [(f, fam_counts[f]) for f in order if f in fam_counts]
    dbs = [d for d in base if not engine or engine in d["engine_families"]]
    kinds = sorted({d["kind"] for d in snap["dbs"]})
    # 자체 점검 결과: DB 별 이슈(행 표시) + 점검 항목별 건수(상단 요약) + ?issue= 필터
    shown_keys = {d["key"] for d in dbs}
    db_checks: dict = {}
    for c in run_checks(snap, svc().settings):
        if c["db_key"] in shown_keys:
            db_checks.setdefault(c["db_key"], []).append(c)
    issue_counts: dict = {}
    for cs in db_checks.values():
        for c in {(c["check"], c["severity"]) for c in cs}:
            issue_counts[c] = issue_counts.get(c, 0) + 1
    sev_order = {"high": 0, "medium": 1, "low": 2, "informational": 3}
    issue_counts = sorted(((k, sv, n) for (k, sv), n in issue_counts.items()),
                          key=lambda x: (sev_order.get(x[1], 9), -x[2]))
    issue = request.args.get("issue", "")
    if issue:
        hit = {k for k, cs in db_checks.items() if any(c["check"] == issue for c in cs)}
        hit_clusters = {(d["account"], d["region"], d["id"]) for d in dbs if d["key"] in hit and d["role"] == "cluster"}
        dbs = [d for d in dbs if d["key"] in hit
               or (d.get("cluster_id") and (d["account"], d["region"], d["cluster_id"]) in hit_clusters)]
    # 클러스터: 멤버 역할(Writer/Reader)과 개수, 멤버는 Writer 먼저
    clusters = {f'{d["account"]}|{d["region"]}|{d["id"]}': d for d in snap["dbs"] if d["role"] == "cluster"}
    for c in clusters.values():
        roles = {}
        for m in c.get("members") or []:
            mid, _, r = m.partition(" (")
            roles[mid] = r.rstrip(")")
        c["_roles"] = roles
        c["n_writer"] = sum(1 for r in roles.values() if r == "writer")
        c["n_reader"] = sum(1 for r in roles.values() if r == "reader")
    for d in dbs:
        c = clusters.get(f'{d["account"]}|{d["region"]}|{d.get("cluster_id")}') if d.get("cluster_id") else None
        d["member_role"] = (c or {}).get("_roles", {}).get(d["id"], "") if c else ""
    pos = {d["key"]: i for i, d in enumerate(dbs)}
    dbs.sort(key=lambda d: (pos[clusters[f'{d["account"]}|{d["region"]}|{d["cluster_id"]}']["key"]]
                            if d.get("cluster_id") and f'{d["account"]}|{d["region"]}|{d["cluster_id"]}' in clusters
                            and clusters[f'{d["account"]}|{d["region"]}|{d["cluster_id"]}']["key"] in pos else pos[d["key"]],
                            d["role"] != "cluster", d.get("member_role") != "writer", d["id"]))
    return page("inventory.html", snap=snap, dbs=dbs, kinds=kinds, kind=kind, engine=engine, families=families, fam_total=sum(1 for d in base if d["role"] == "cluster" or not d.get("cluster_id")),
                new_keys=svc().history.recent_new_keys(7), clusters=clusters, db_checks=db_checks,
                issue_counts=issue_counts, issue=issue)


@app.route("/db")
def db_detail():
    snap = svc().snapshot()
    d = snap["db_by_key"].get(request.args.get("key", ""))
    if not d:
        abort(404)
    same = [x for x in snap["dbs"] if x["account"] == d["account"] and x["region"] == d["region"] and x["key"] != d["key"]]
    if d["role"] == "cluster":
        related = [x for x in same if x.get("cluster_id") == d["id"]]
    elif d.get("cluster_id"):
        related = [x for x in same if (x["role"] == "cluster" and x["id"] == d["cluster_id"])
                   or x.get("cluster_id") == d["cluster_id"]]
    else:
        related = []
    cluster = next((x for x in related if x["role"] == "cluster"), None)
    log_groups = d["log_groups"] + (cluster["log_groups"] if cluster else [])
    domains = d["domains"] + (cluster["domains"] if cluster else [])
    hist = svc().history.changes(days=None, key=d["key"], limit=200)
    tz_off = int(core.DISPLAY_TZ.utcoffset(None).total_seconds() // 60)
    cluster_subs = cluster["subs"] if cluster else []
    vkey = cluster["key"] if cluster else d["key"]
    ver = next((r for r in (VERSION_RESULT.get("data") or {}).get("rows", []) if r["key"] == vkey), None)
    net_locs_ = {}
    net = []
    if NET_RAW:
        for e in net_eval({"dbs": [d]}):
            net_locs_[e["loc"]["id"]] = e["loc"]["name"]
            net += [r for r in e["rows"] if r["key"] == d["key"]]
    my_keys = {d["key"]} | ({cluster["key"]} if cluster else set())
    checks = [c for c in run_checks(snap, svc().settings) if c["db_key"] in my_keys]
    return page("db_detail.html", snap=snap, d=d, related=related, cluster=cluster, log_groups=log_groups, domains=domains, rec_types=REC_TYPES,
                checks=checks,
                cluster_subs=cluster_subs, BAD_CATS=BAD_CATS, WARN_CATS=WARN_CATS, net=net, ver=ver,
                net_at=max((r["at"] for r in NET_RAW.values()), default=None), net_locs=net_locs_,
                hist=hist, ranges=RANGES, tz_off=tz_off, raw=json.dumps(d["raw"], indent=2, ensure_ascii=False, default=str))


@app.route("/api/metrics")
def api_metrics():
    snap = svc().snapshot()
    d = snap["db_by_key"].get(request.args.get("key", ""))
    if not d:
        abort(404)
    if d["kind"] == "VM":
        return {"charts": [], "notes": ["사내 VM 은 CloudWatch 지표가 없습니다."]}
    if d.get("cloud") == "ali":
        return {"charts": [], "notes": ["알리바바 클라우드 DB 지표(CloudMonitor)는 아직 지원하지 않습니다."]}
    hours = hours_param()
    members = [x for x in snap["dbs"] if d["role"] == "cluster" and x.get("cluster_id") == d["id"]
               and x["account"] == d["account"] and x["region"] == d["region"]]
    try:
        data = METRIC_CACHE.get(("db", d["key"], hours),
                                lambda: mx.db_charts(svc()._acct(d["account"]), d, members, hours))
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}, 502
    return data


@app.route("/metrics")
def metrics_compare():
    snap = fsnap()
    metric = request.args.get("metric", "cpu")
    if metric not in mx.COMPARE:
        metric = "cpu"
    kind = request.args.get("kind", "")
    hours = hours_param()
    dbs = [d for d in snap["dbs"] if d["role"] == "instance" and d["kind"] != "VM" and d.get("cloud", "aws") == "aws"
           and (not kind or d["kind"] == kind)]
    groups: dict = {}
    for d in dbs:
        groups.setdefault((d["account"], d["region"]), []).append(d)

    def load(acct_region, items):
        a, r = acct_region
        key = ("cmp", a, r, metric, hours, tuple(sorted(x["key"] for x in items)))
        return METRIC_CACHE.get(key, lambda: mx.compare_series(svc()._acct(a), r, items, metric, hours))
    rows, errors = [], []
    futs = [(g, svc().pool.submit(load, g, items)) for g, items in groups.items()]
    for g, f in futs:
        try:
            rows += f.result()
        except Exception as e:  # noqa: BLE001
            errors.append(f"{g[0]} / {g[1]}: {type(e).__name__}: {e}")
    for r in rows:
        vals = [v for _, v in r["points"]]
        r["avg"] = sum(vals) / len(vals) if vals else None
        r["max"] = max(vals) if vals else None
        r["last"] = vals[-1] if vals else None
    rows.sort(key=lambda r: (r["max"] is None, -(r["max"] or 0)))
    title, unit = mx.COMPARE[metric]
    end = datetime.now(timezone.utc)
    top = [r for r in rows if r["points"]][:8]
    chart = {"id": f"compare-{metric}", "title": f"{title} — 최대값 상위 {len(top)}개", "unit": unit,
             "series": [{"name": f'{r["name"]} ({r["account"]})', "points": r["points"]} for r in top]}
    opts = {"start": int((end - timedelta(hours=hours)).timestamp() * 1000), "end": int(end.timestamp() * 1000),
            "period": mx.pick_period(hours, True), "tzOffsetMin": int(core.DISPLAY_TZ.utcoffset(None).total_seconds() // 60)}
    kinds = sorted({d["kind"] for d in snap["dbs"]})
    return page("metrics.html", snap=snap, metric=metric, metrics=mx.COMPARE, hours=hours, ranges=RANGES,
                rows=rows, chart=chart, opts=opts, kinds=kinds, kind=kind, unit=unit, metric_errors=errors)
