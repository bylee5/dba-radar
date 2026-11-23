"""알리바바 유지관리(예정된 운영 작업) · 이벤트 — AWS 유지관리 · 이벤트 화면과 같은 행 형식.

  유지관리  RDS DescribeActiveOperationTasks · PolarDB DescribePendingMaintenanceActions
  이벤트    RDS DescribeEvents (최근 14일)
행에 db_ref = (계정, 리전, 유형, ID) 를 넣어 Service 가 DB 와 연결한다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .base import region_safe, safe
from .client import CLOUD, AliAccount, parse_time

EVENT_DAYS = 14


def _maint_row(acct: AliAccount, region: str, kind: str, ident: str, action: str, desc: str, start, deadline, status: str):
    return {"account": acct.name, "region": region, "source": kind, "cloud": CLOUD, "arn": ident, "resource": ident,
            "resource_type": "instance" if kind == "AliRDS" else "cluster", "action": action, "description": desc,
            "current_apply": parse_time(start), "auto_applied_after": None, "forced_apply": parse_time(deadline),
            "opt_in": status, "db_key": None, "db_ref": (acct.name, region, kind, ident)}


@region_safe
def collect_maint(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    rows = []
    for t in acct.pages("rds", region, "DescribeActiveOperationTasks", "Items", page_size=100):
        rows.append(_maint_row(acct, region, "AliRDS", t.get("InsName") or t.get("DBInstanceId") or "",
                               t.get("TaskTypeEn") or t.get("TaskType") or "", t.get("ImpactEn") or t.get("ChangeLevelEn") or
                               t.get("Impact") or "", t.get("SwitchTime") or t.get("StartTime"), t.get("Deadline"),
                               str(t.get("Status") or "")))
    pol = safe(lambda: acct.pages("polardb", region, "DescribePendingMaintenanceActions", "Items",
                                  {"TaskType": "all"}, page_size=50), []) or []
    for t in pol:
        rows.append(_maint_row(acct, region, "PolarDB", t.get("DBClusterId") or "", t.get("TaskType") or "",
                               t.get("Comment") or "", t.get("SwitchTime") or t.get("StartTime"),
                               t.get("Deadline"), str(t.get("Status") or "")))
    return rows


CAT_WORDS = (("failover", ("failover", "switch", "ha")), ("failure", ("fail", "error", "crash", "down", "interrupt", "fault")),
             ("maintenance", ("maintain", "maintenance", "upgrade", "migrat", "restart", "reboot")),
             ("low storage", ("storage", "disk")), ("security", ("security", "whitelist")))


def categories(name: str, etype: str) -> list[str]:
    """알리바바 이벤트 이름 · 유형 → AWS 이벤트 범주와 같은 말 (화면의 색 · 필터를 그대로 쓰기 위해)."""
    t = f"{name} {etype}".lower()
    cats = [c for c, words in CAT_WORDS if any(w in t for w in words)]
    return cats or ["notification"]


@region_safe
def collect_events(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=EVENT_DAYS)
    items = acct.pages("rds", region, "DescribeEvents", "EventItems.EventItems",
                       {"StartTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "EndTime": end.strftime("%Y-%m-%dT%H:%M:%SZ")},
                       page_size=100)
    rows = []
    for e in items:
        name, etype = e.get("EventName") or "", e.get("EventType") or ""
        rid = e.get("ResourceName") or ""
        msg = " · ".join(x for x in (name, e.get("EventReason") or "", e.get("EventPayload") or "") if x)
        rows.append({"account": acct.name, "region": region, "cloud": CLOUD, "rtype": "event", "service": "AliRDS",
                     "source_type": (e.get("ResourceType") or "instance").lower(), "source_id": rid, "source_arn": "",
                     "message": msg[:500], "categories": categories(name, etype),
                     "date": parse_time(e.get("EventTime") or e.get("EventRecordTime")),
                     "db_ref": (acct.name, region, "AliRDS", rid)})
    return rows
