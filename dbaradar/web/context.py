"""화면 공통: 계정 · 리전 · 클라우드 필터, 필터를 적용한 스냅샷(fsnap), 페이지 렌더링(page)."""
from __future__ import annotations

from flask import render_template, request

from .. import terms
from ..service import TTLCache
from . import core
from .core import app, svc


def filters():
    accounts = [a for a in request.args.getlist("account") if a]
    regions = [r for r in request.args.getlist("region") if r]
    return accounts or None, regions or None


CLOUDS = [("aws", "AWS"), ("ali", "알리바바"), ("vm", "사내 (VM)")]


def sel_cloud() -> str:
    c = request.args.get("cloud", "")
    return c if c in dict(CLOUDS) else ""


def account_cloud() -> dict:
    s = svc()
    out = {a.name: "aws" for a in s.accounts}
    out.update({a.name: "ali" for a in s.ali_accounts})
    out.update({v["name"]: "vm" for v in s.vcenters})
    return out


def page(template, **ctx):
    accounts, regions = filters()
    s = svc()
    return render_template(template, all_accounts=s.account_names(), all_regions=s.all_regions(),
                           refreshing=s.refreshing, last_refresh=s.last_refresh, has_ali=bool(s.ali_accounts),
                           has_aws=bool(s.accounts), site_name=s.settings.get("site_name") or "DBA Radar",
                           site_links=[x for x in (s.settings.get("site_links") or []) if x.get("url")],
                           sel_accounts=accounts or [], sel_regions=regions or [], demo=app.config.get("DEMO"),
                           clouds=[(k, t) for k, t in CLOUDS if k in set(account_cloud().values())],
                           sel_cloud=sel_cloud(), has_people=bool(core.PEOPLE and core.PEOPLE.enabled),
                           has_audit=core.AUDIT is not None, **ctx)


def fsnap():
    """전체 스냅샷(계정 간 도메인 매칭을 위해 항상 전체 조회)을 만든 뒤 화면 필터를 적용."""
    snap = svc().snapshot()
    accounts, regions = filters()
    cloud = sel_cloud()
    if not accounts and not regions and not cloud:
        return snap
    acloud = account_cloud()

    def ok(r):  # 클라우드: 행의 cloud 값(알리바바) · VM 여부, 그 외 AWS 데이터셋(로그 · DMS · S3 …)은 aws
        return (not accounts or r["account"] in accounts) and (not regions or r["region"] in regions)             and (not cloud or terms.cloud_of(r) == cloud)

    dbs = [d for d in snap["dbs"] if ok(d)]
    keys = {d["key"] for d in dbs}
    return {**snap, "dbs": dbs,
            "records": [r for r in snap["records"]
                        if (r["db_key"] in keys) or (not r["db_key"] and (not accounts or r["account"] in accounts)
                                                       and cloud in ("", "aws"))],
            "zones": [z for z in snap["zones"] if (not accounts or z["account"] in accounts) and cloud in ("", "aws")],
            "logs": [g for g in snap["logs"] if ok(g)], "dms": [x for x in snap["dms"] if ok(x)],
            "maint": [m for m in snap["maint"] if ok(m)], "recs": [r for r in snap["recs"] if ok(r)],
            "elbs": [x for x in snap["elbs"] if ok(x)],
            "dms_instances": [x for x in snap["dms_instances"] if ok(x)],
            "events": [x for x in snap["events"] if ok(x)], "subs": [x for x in snap["subs"] if ok(x)],
            "denied": [x for x in snap["denied"] if ok(x)],
            "s3": [x for x in snap["s3"] if ok(x)], "lambdas": [x for x in snap["lambdas"] if ok(x)],
            "dts": [x for x in snap.get("dts", []) if ok(x)],
            "errors": [e for e in snap["errors"] if (not accounts or e["account"] in accounts)
                       and (not cloud or acloud.get(e["account"], "aws") == cloud)]}


def top_level(d):
    """클러스터 또는 단독 인스턴스 (클러스터 멤버 인스턴스 제외)."""
    return d["role"] == "cluster" or not d.get("cluster_id")


AWS_DB_SUFFIXES = (".rds.amazonaws.com", ".docdb.amazonaws.com", ".neptune.amazonaws.com")


METRIC_CACHE = TTLCache(60)


RANGES = [(1, "1시간"), (6, "6시간"), (24, "1일"), (72, "3일"), (168, "7일"), (336, "14일")]


def hours_param():
    try:
        h = float(request.args.get("hours", 6))
    except ValueError:
        h = 6
    return max(0.5, min(h, 24 * 15))
