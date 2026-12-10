"""DB 인벤토리 · DB 상세 · 지표(차트 API · 지표 비교)."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from flask import abort, render_template, request
from markupsafe import escape

from ... import alicloud
from ...aws import metrics as mx
from ...serverstatus import summary
from ...checks import run_checks
from ...notify import logs_attach
from ...service import TTLCache
from ...terms import cloud_of
from .. import core
from ..context import METRIC_CACHE, RANGES, fsnap, hours_param, page
from ..filters import f_dt as fmt_dt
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
    full = svc().snapshot()  # 클러스터 로그 그룹은 필터와 관계없이 찾아야 함
    log_links = {d["key"]: db_log_links(d, full) for d in dbs if cloud_of(d) in ("aws", "ali")}
    return page("inventory.html", snap=snap, dbs=dbs, kinds=kinds, kind=kind, engine=engine, families=families, fam_total=sum(1 for d in base if d["role"] == "cluster" or not d.get("cluster_id")),
                log_links=log_links,
                new_keys=svc().history.recent_new_keys(7), clusters=clusters, db_checks=db_checks,
                issue_counts=issue_counts, issue=issue)


def db_log_links(d: dict, snap: dict) -> dict:
    """DB 의 로그 링크 — AWS: CloudWatch 로그 그룹 (logs_attach), 알리바바: DB 로그 API 전용 화면."""
    if cloud_of(d) == "ali":
        ks = alicloud.dblogs.kinds(d)
        # 백그라운드(요청 밖)에서도 쓰므로 url_for 대신 직접 만든다
        link = lambda k, m: "/logs/ali?" + urlencode({"key": d["key"], "type": k, "minutes": m})  # noqa: E731
        groups = [{"type": t, "kind": k, "group": "", "stream": None, "url": link(k, 60)}
                  for k, t in (("error", "오류 로그"), ("slow", "슬로 쿼리")) if k in ks]
        errors = [{"group": "", "stream": None, "pattern": "", "url": link("error", 1440)}] if "error" in ks else []
        return {"groups": groups, "errors": errors}
    return logs_attach.log_links(d, snap)


DB_ERR_CACHE = TTLCache(900)
DB_ERR_LIMIT = 100
DB_ERR_MAX_AGE = 900          # 수집 주기(기본 10분)마다 백그라운드로 미리 조회 → 화면은 저장된 값을 바로 표시
DB_ERR_WORKERS = 4            # CloudWatch Logs FilterLogEvents 한도(계정 · 리전당 초당 5회) 안에서


def _db_err_loader(d: dict, errs: list[dict]):
    def load():
        total, more, events = 0, False, []
        for e in errs:
            if cloud_of(d) == "ali":
                ev = svc().ali_log_events(d, "error", 1440, DB_ERR_LIMIT)
            else:
                ev = svc().log_events(d["account"], d["region"], e["group"], e["stream"], 1440, e["pattern"], DB_ERR_LIMIT)
            total += len(ev)
            more |= len(ev) >= DB_ERR_LIMIT
            events += ev
        events.sort(key=lambda x: -x["ts"])
        last = events[0] if events else None
        return {"count": total, "more": more, "last_ts": last["ts"] if last else None,
                "last_msg": logs_attach._short(last["message"]) if last else "",
                "recent": [{"ts": x["ts"], "msg": logs_attach._short(x["message"])} for x in events[:5]]}
    return load


def db_log_error_summary(snap: dict, fetch: bool = True) -> dict:
    """DB 키 → 최근 24시간 오류 로그 요약 {count, more, last_ts, last_msg, recent}.
    fetch=True: 오래된 값은 다시 조회 (수집 직후 · 알림 판정), False: 이미 조회해 둔 값만 (화면 · 미리보기)."""
    out: dict = {}
    jobs = []
    for d in snap["dbs"]:
        if cloud_of(d) not in ("aws", "ali"):
            continue
        if not fetch:
            v = DB_ERR_CACHE.peek(("db-log-err", d["key"]))
            if v:
                out[d["key"]] = v
            continue
        errs = db_log_links(d, snap)["errors"]
        if errs:
            jobs.append((d, errs))

    def one(job):
        d, errs = job
        try:
            return d["key"], DB_ERR_CACHE.get(("db-log-err", d["key"]), _db_err_loader(d, errs), max_age=DB_ERR_MAX_AGE)
        except Exception:  # noqa: BLE001 - 화면에서 다시 시도
            return d["key"], None
    with ThreadPoolExecutor(max_workers=DB_ERR_WORKERS) as ex:
        for k, v in ex.map(one, jobs):
            if v:
                out[k] = v
    return out


def warm_db_log_errors():
    """수집이 끝난 뒤: 오류 로그가 있는 DB 의 최근 24시간 오류 건수를 미리 조회해 캐시 (화면 로딩을 기다리지 않게)."""
    snap = svc().snapshot()
    db_log_error_summary(snap)
    return sum(1 for d in snap["dbs"] if cloud_of(d) in ("aws", "ali") and db_log_links(d, snap)["errors"])


@app.route("/api/db-log-errors")
def api_db_log_errors():
    """인벤토리 '오류' 링크: DB 의 오류 로그(엔진별 필터)에서 최근 24시간 건수 · 마지막 줄 (백그라운드로 미리 조회)."""
    key = request.args.get("key", "")
    snap = svc().snapshot()
    d = snap["db_by_key"].get(key)
    if not d:
        abort(404)
    errs = db_log_links(d, snap)["errors"]
    if not errs:
        return {"count": 0, "more": False, "missing": True}
    try:
        return DB_ERR_CACHE.get(("db-log-err", key), _db_err_loader(d, errs), max_age=DB_ERR_MAX_AGE)
    except Exception as e:  # noqa: BLE001
        if "ResourceNotFound" in str(e):
            return {"count": 0, "more": False, "missing": True}
        return {"error": f"{type(e).__name__}: {e}"[:200]}, 502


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
    ll = db_log_links(d, snap) if cloud_of(d) in ("aws", "ali") else {"groups": [], "errors": []}
    stream_of = {g["group"]: g["stream"] for g in ll["groups"]}
    kind_of = {g["group"]: g["kind"] for g in ll["groups"]}
    return page("db_detail.html", snap=snap, d=d, related=related, cluster=cluster, log_groups=log_groups, domains=domains, rec_types=REC_TYPES,
                log_links=ll, stream_of=stream_of, kind_of=kind_of,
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


STATUS_LEVELS = [("", "전체"), ("issue", "문제만"), ("ok", "정상"), ("na", "값 없음"), ("stopped", "중지")]


def _status_view(max_age: float):
    """서버 상태 화면 · 갱신 API 공통: 화면 필터(계정 · 리전 · 클라우드 · 유형 · 색)를 적용한 타일. 순서는 이름순 고정."""
    snap = fsnap()
    keys = {d["key"] for d in snap["dbs"]}
    res = svc().server_status(max_age=max_age)
    tiles = [t for t in res["tiles"] if t["key"] in keys]
    kinds = sorted({t["kind"] for t in tiles})
    kind = request.args.get("kind", "")
    if kind:
        tiles = [t for t in tiles if t["kind"] == kind]
    sm = summary(tiles)
    lv = request.args.get("lv", "")
    if lv == "issue":
        tiles = [t for t in tiles if t["level"] in ("bad", "warn")]
    elif lv:
        tiles = [t for t in tiles if t["level"] == lv]
    return dict(snap=snap, tiles=tiles, sm=sm, st=res["st"], kinds=kinds, kind=kind, lv=lv, levels=STATUS_LEVELS,
                status_at=res["at"], status_errors=res["errors"])


@app.route("/metrics")
def server_status():
    """서버 상태: 서버마다 지금의 CPU · 메모리 · /data · 연결 수 타일. 화면에 머무는 동안 1분마다 바뀐 칸만 갱신."""
    return page("status.html", **_status_view(0 if request.args.get("fresh") else 50))


@app.route("/api/server-status")
def api_server_status():
    """서버 상태 1분 갱신: 타일 HTML(같은 템플릿) + 요약 숫자. 50초 안의 결과는 다시 써서 여러 화면이 열려 있어도 조회는 한 번."""
    v = _status_view(50)
    errors = "".join(f'<div class="alert small">조회 실패 — {escape(e)}</div>' for e in v["status_errors"])
    return {"html": render_template("_status_tiles.html", **v), "count": len(v["tiles"]), "total": v["sm"]["total"],
            "bad": v["sm"]["bad"], "warn": v["sm"]["warn"], "at": fmt_dt(v["status_at"]), "errors": errors}
