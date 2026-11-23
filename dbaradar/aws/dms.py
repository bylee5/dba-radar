"""DMS: 복제 인스턴스 · 작업(태스크) · 엔드포인트 · Serverless, 작업 상세 · 이벤트 · 지표 기반 발견."""
from __future__ import annotations

from datetime import datetime, timezone

from botocore.exceptions import ClientError

from .guard import guarded
from .session import AccountSession, paginate


def collect_dms(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """반환: kind in ('instance', 'endpoint', 'task', 'serverless')."""
    dms = acct.client("dms", region)
    instances = guarded(acct, "dms:DescribeReplicationInstances",
                        lambda: paginate(dms, "describe_replication_instances", "ReplicationInstances"))
    endpoints = paginate(dms, "describe_endpoints", "Endpoints")
    tasks = paginate(dms, "describe_replication_tasks", "ReplicationTasks", WithoutSettings=True)
    try:
        configs = paginate(dms, "describe_replication_configs", "ReplicationConfigs")
        replications = paginate(dms, "describe_replications", "Replications") if configs else []
    except (ClientError, AttributeError):
        configs, replications = [], []
    if not (instances or endpoints or tasks or configs):
        return []

    base = {"account": acct.name, "region": region}
    ep_by_arn = {}
    rows = []
    for e in endpoints:
        rec = {**base, "kind": "endpoint", "id": e["EndpointIdentifier"], "arn": e["EndpointArn"],
               "endpoint_type": e.get("EndpointType"), "engine": e.get("EngineDisplayName") or e.get("EngineName"),
               "server": e.get("ServerName", ""), "port": e.get("Port"), "database": e.get("DatabaseName", ""),
               "ssl": e.get("SslMode"), "status": e.get("Status"), "db_key": None, "raw": e}
        ep_by_arn[e["EndpointArn"]] = rec
        rows.append(rec)
    inst_by_arn = {}
    for i in instances:
        rec = {**base, "kind": "instance", "id": i["ReplicationInstanceIdentifier"], "arn": i["ReplicationInstanceArn"],
               "resource_id": i["ReplicationInstanceArn"].rsplit(":", 1)[-1],
               "class": i.get("ReplicationInstanceClass"), "engine_version": i.get("EngineVersion"),
               "status": i.get("ReplicationInstanceStatus"), "storage": i.get("AllocatedStorage"),
               "multi_az": i.get("MultiAZ"), "public": i.get("PubliclyAccessible"),
               "az": i.get("AvailabilityZone"),
               "vpc_id": (i.get("ReplicationSubnetGroup") or {}).get("VpcId", ""),
               "subnet_group": (i.get("ReplicationSubnetGroup") or {}).get("ReplicationSubnetGroupIdentifier", ""),
               "security_groups": [g["VpcSecurityGroupId"] for g in i.get("VpcSecurityGroups", [])],
               "private_ips": i.get("ReplicationInstancePrivateIpAddresses", []),
               "created": i.get("InstanceCreateTime"), "raw": i}
        inst_by_arn[i["ReplicationInstanceArn"]] = rec
        rows.append(rec)
    for t in tasks:
        st = t.get("ReplicationTaskStats") or {}
        src, tgt = ep_by_arn.get(t.get("SourceEndpointArn"), {}), ep_by_arn.get(t.get("TargetEndpointArn"), {})
        rows.append({**base, "kind": "task", "id": t["ReplicationTaskIdentifier"], "arn": t["ReplicationTaskArn"],
                     "resource_id": t["ReplicationTaskArn"].rsplit(":", 1)[-1],
                     "status": t.get("Status"), "migration_type": t.get("MigrationType"),
                     "source": src.get("id", t.get("SourceEndpointArn")), "source_engine": src.get("engine", ""),
                     "target": tgt.get("id", t.get("TargetEndpointArn")), "target_engine": tgt.get("engine", ""),
                     "instance": inst_by_arn.get(t.get("ReplicationInstanceArn"), {}).get("id", t.get("ReplicationInstanceArn")),
                     "progress": st.get("FullLoadProgressPercent"), "tables_loaded": st.get("TablesLoaded"),
                     "tables_loading": st.get("TablesLoading"), "tables_queued": st.get("TablesQueued"),
                     "tables_errored": st.get("TablesErrored"),
                     "started": st.get("StartDate") or t.get("ReplicationTaskStartDate"), "stopped": st.get("StopDate"),
                     "stop_reason": t.get("StopReason", ""), "last_failure": t.get("LastFailureMessage", ""),
                     "created": t.get("ReplicationTaskCreationDate"), "raw": t})
    rep_by_cfg = {r["ReplicationConfigArn"]: r for r in replications}
    for c in configs:
        r = rep_by_cfg.get(c["ReplicationConfigArn"], {})
        st = r.get("ReplicationStats") or {}
        src, tgt = ep_by_arn.get(c.get("SourceEndpointArn"), {}), ep_by_arn.get(c.get("TargetEndpointArn"), {})
        rows.append({**base, "kind": "serverless", "id": c["ReplicationConfigIdentifier"], "arn": c["ReplicationConfigArn"],
                     "resource_id": c["ReplicationConfigArn"].rsplit(":", 1)[-1],
                     "status": r.get("Status", "-"), "migration_type": c.get("ReplicationType"),
                     "source": src.get("id", ""), "source_engine": src.get("engine", ""),
                     "target": tgt.get("id", ""), "target_engine": tgt.get("engine", ""),
                     "instance": "Serverless", "progress": st.get("FullLoadProgressPercent"),
                     "tables_loaded": st.get("TablesLoaded"), "tables_loading": st.get("TablesLoading"),
                     "tables_queued": st.get("TablesQueued"), "tables_errored": st.get("TablesErrored"),
                     "started": st.get("StartDate"), "stopped": st.get("StopDate"),
                     "stop_reason": r.get("StopReason", ""), "last_failure": r.get("FailureMessages", [""])[0] if r.get("FailureMessages") else "",
                     "created": c.get("ReplicationConfigCreateTime"), "raw": {"config": c, "replication": r}})
    return rows


def dms_task_detail(acct: AccountSession, region: str, arn: str) -> dict:
    dms = acct.client("dms", region)
    tasks = dms.describe_replication_tasks(Filters=[{"Name": "replication-task-arn", "Values": [arn]}],
                                           WithoutSettings=False)["ReplicationTasks"]
    task = tasks[0] if tasks else {}
    stats = paginate(dms, "describe_table_statistics", "TableStatistics", ReplicationTaskArn=arn) if task else []
    return {"task": task, "table_stats": stats}


def collect_dms_metrics(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """CloudWatch AWS/DMS 지표로 복제 인스턴스·태스크를 찾음 (DMS API 권한 없이도 동작).
    지표는 최근 2주 내 데이터가 있는 것만 조회되므로, 오래 멈춘 인스턴스는 빠질 수 있다."""
    cw = acct.client("cloudwatch", region)
    found: dict[str, set] = {}
    for m in paginate(cw, "list_metrics", "Metrics", Namespace="AWS/DMS", MetricName="CPUUtilization"):
        dd = {d["Name"]: d["Value"] for d in m["Dimensions"]}
        inst = dd.get("ReplicationInstanceIdentifier")
        if not inst or set(dd) - {"ReplicationInstanceIdentifier", "ReplicationTaskIdentifier"}:
            continue
        tasks = found.setdefault(inst, set())
        if dd.get("ReplicationTaskIdentifier"):
            tasks.add(dd["ReplicationTaskIdentifier"])
    return [{"account": acct.name, "region": region, "instance": k, "task_ids": sorted(v)} for k, v in sorted(found.items())]


def dms_events(acct: AccountSession, region: str, source_type: str, source_id: str, days: int = 14) -> list[dict]:
    """DMS 이벤트 (최대 14일). source_type: replication-instance | replication-task"""
    dms = acct.client("dms", region)
    evs = paginate(dms, "describe_events", "Events", SourceType=source_type, SourceIdentifier=source_id,
                   Duration=min(days, 14) * 24 * 60)
    return sorted(({"date": e.get("Date"), "message": e.get("Message", ""), "categories": e.get("EventCategories", []),
                    "source": e.get("SourceIdentifier")} for e in evs),
                  key=lambda e: e["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
