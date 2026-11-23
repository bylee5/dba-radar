"""CloudWatch Logs: DB · DMS 로그 그룹 분류, 스트림 · 이벤트 조회."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .session import AccountSession, paginate


RDS_LOG_RE = re.compile(r"^/aws/rds/(instance|cluster)/([^/]+)/(.+)$")
DOCDB_LOG_RE = re.compile(r"^/aws/docdb/([^/]+)/(.+)$")
NEPTUNE_LOG_RE = re.compile(r"^/aws/neptune/([^/]+)/(.+)$")


def classify_log_group(name: str) -> dict:
    m = RDS_LOG_RE.match(name)
    if m:
        return {"source": "RDS", "db_role": m.group(1), "db_id": m.group(2), "log_type": m.group(3)}
    if name.startswith("/aws/rds/proxy/"):
        return {"source": "RDS Proxy", "db_role": None, "db_id": name.removeprefix("/aws/rds/proxy/"), "log_type": "proxy"}
    m = DOCDB_LOG_RE.match(name)
    if m:
        return {"source": "DocDB", "db_role": "cluster", "db_id": m.group(1), "log_type": m.group(2)}
    m = NEPTUNE_LOG_RE.match(name)
    if m:
        return {"source": "Neptune", "db_role": "cluster", "db_id": m.group(1), "log_type": m.group(2)}
    if name.startswith("dms-tasks-"):
        return {"source": "DMS", "db_role": None, "db_id": name.removeprefix("dms-tasks-"), "log_type": "task"}
    if name.startswith("dms-serverless-"):
        rid = name.removeprefix("dms-serverless-replication-").removeprefix("dms-serverless-")
        return {"source": "DMS", "db_role": "serverless", "db_id": rid, "log_type": "serverless"}
    return {"source": "EC2", "db_role": None, "db_id": None, "log_type": name.rsplit("/", 1)[-1]}


def collect_log_groups(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    logs = acct.client("logs", region)
    ec2c = settings.get("ec2_db") or {}
    lconf = settings.get("logs") or {}
    prefixes = ["/aws/rds/", "/aws/docdb/", "/aws/neptune/", *(ec2c.get("log_group_prefixes") or []),
                *(lconf.get("extra_prefixes") or [])]
    if lconf.get("include_dms", True):
        prefixes += ["dms-tasks-", "dms-serverless-"]
    groups: dict[str, dict] = {}
    for p in prefixes:
        for g in paginate(logs, "describe_log_groups", "logGroups", logGroupNamePrefix=p):
            groups[g["logGroupName"]] = g
    for pat in ec2c.get("log_group_patterns") or []:
        for g in paginate(logs, "describe_log_groups", "logGroups", logGroupNamePattern=pat):
            groups[g["logGroupName"]] = g
    rows = []
    for name, g in groups.items():
        rows.append({
            "account": acct.name, "region": region, "name": name,
            "retention_days": g.get("retentionInDays"), "stored_bytes": g.get("storedBytes", 0),
            "created": datetime.fromtimestamp(g["creationTime"] / 1000, tz=timezone.utc) if g.get("creationTime") else None,
            "kms": bool(g.get("kmsKeyId")), "log_class": g.get("logGroupClass", "STANDARD"),
            "db_key": None, "db_label": "",
            **classify_log_group(name),
        })
    return rows


def list_log_streams(acct: AccountSession, region: str, group: str, limit: int = 50) -> list[dict]:
    logs = acct.client("logs", region)
    resp = logs.describe_log_streams(logGroupName=group, orderBy="LastEventTime", descending=True, limit=limit)
    out = []
    for s in resp.get("logStreams", []):
        ts = s.get("lastEventTimestamp")
        out.append({"name": s["logStreamName"],
                    "last_event": datetime.fromtimestamp(ts / 1000, tz=timezone.utc) if ts else None,
                    "stored_bytes": s.get("storedBytes", 0)})
    return out


def fetch_log_events(acct: AccountSession, region: str, group: str, stream: str | None,
                     minutes: int, pattern: str, limit: int, start_ms: int | None = None,
                     end_ms: int | None = None) -> list[dict]:
    """로그 이벤트. start_ms/end_ms 를 주면 그 구간(특정 시각 전후), 아니면 최근 minutes 분."""
    logs = acct.client("logs", region)
    start = start_ms if start_ms is not None else \
        int((datetime.now(timezone.utc) - timedelta(minutes=minutes)).timestamp() * 1000)
    end = {"endTime": end_ms} if end_ms is not None else {}
    events: list[dict] = []
    if stream and not pattern:
        # 특정 스트림의 최신 로그 (구간 끝에서부터)
        resp = logs.get_log_events(logGroupName=group, logStreamName=stream, startTime=start, **end,
                                   startFromHead=False, limit=min(limit, 10000))
        raw = resp.get("events", [])
        events = [{"ts": e["timestamp"], "stream": stream, "message": e["message"]} for e in raw]
    else:
        kwargs = {"logGroupName": group, "startTime": start, "limit": min(limit, 10000), **end}
        if stream:
            kwargs["logStreamNames"] = [stream]
        if pattern:
            kwargs["filterPattern"] = pattern
        token = None
        while len(events) < limit:
            if token:
                kwargs["nextToken"] = token
            resp = logs.filter_log_events(**kwargs)
            events += [{"ts": e["timestamp"], "stream": e.get("logStreamName", ""), "message": e["message"]}
                       for e in resp.get("events", [])]
            token = resp.get("nextToken")
            if not token:
                break
        events = events[-limit:]
    for e in events:
        e["time"] = datetime.fromtimestamp(e["ts"] / 1000, tz=timezone.utc)
    events.sort(key=lambda e: e["ts"], reverse=True)
    return events
