"""RDS · Aurora · DocumentDB · Neptune: 인스턴스 · 클러스터, 백업 · 스냅샷, 예약 인스턴스(약정) 적용."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

from ..common import make_key, tags_to_dict
from .ec2 import instance_type_specs, vpc_and_sg_names
from .session import AccountSession, paginate


def db_kind(engine: str) -> str:
    e = (engine or "").lower()
    if e == "docdb":
        return "DocDB"
    if e.startswith("aurora"):
        return "Aurora"
    if e == "neptune":
        return "Neptune"
    return "RDS"


def collect_rds(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    rds = acct.client("rds", region)
    instances = paginate(rds, "describe_db_instances", "DBInstances")
    clusters = paginate(rds, "describe_db_clusters", "DBClusters")
    if not instances and not clusters:
        return []
    subnet_groups = {g["DBSubnetGroupName"]: g for g in paginate(rds, "describe_db_subnet_groups", "DBSubnetGroups")}
    try:
        cluster_eps = paginate(rds, "describe_db_cluster_endpoints", "DBClusterEndpoints")
    except ClientError:
        cluster_eps = []
    vpc_names, sg_names = vpc_and_sg_names(acct, region)
    specs = instance_type_specs(acct, region, {i.get("DBInstanceClass", "") for i in instances}
                                 | {c.get("DBClusterInstanceClass", "") for c in clusters})
    account_id = acct.account_id
    inst_class = {i["DBInstanceIdentifier"]: i.get("DBInstanceClass", "") for i in instances}

    def _try(op, key, **kw):
        try:
            return paginate(rds, op, key, **kw)
        except ClientError:
            return []
    snaps_i: dict[str, list] = {}
    for x in _try("describe_db_snapshots", "DBSnapshots"):
        snaps_i.setdefault(x.get("DBInstanceIdentifier"), []).append(_snap_row(x, False))
    snaps_c: dict[str, list] = {}
    for x in _try("describe_db_cluster_snapshots", "DBClusterSnapshots"):
        snaps_c.setdefault(x.get("DBClusterIdentifier"), []).append(_snap_row(x, True))
    auto_bk = {b.get("DbiResourceId"): b for b in _try("describe_db_instance_automated_backups", "DBInstanceAutomatedBackups")
               if b.get("Status") in ("active", None)}
    reserved = reserved_coverage(instances, _try("describe_reserved_db_instances", "ReservedDBInstances"))

    def subnet_info(name):
        g = subnet_groups.get(name) or {}
        subnets = [f'{s["SubnetIdentifier"]} ({s.get("SubnetAvailabilityZone", {}).get("Name", "")})'
                   for s in g.get("Subnets", [])]
        return g.get("VpcId", ""), subnets

    def sgs(lst):
        return [f'{s["VpcSecurityGroupId"]} ({sg_names.get(s["VpcSecurityGroupId"], "?")})' for s in lst or []]

    def storage_str(obj):
        parts = []
        if obj.get("AllocatedStorage"):
            parts.append(f'{obj["AllocatedStorage"]} GiB')
        if obj.get("StorageType"):
            parts.append(obj["StorageType"])
        if obj.get("Iops"):
            parts.append(f'{obj["Iops"]} IOPS')
        if obj.get("StorageThroughput"):
            parts.append(f'{obj["StorageThroughput"]} MiB/s')
        return " / ".join(parts)

    rows: list[dict] = []
    for c in clusters:
        kind = db_kind(c.get("Engine"))
        cid = c["DBClusterIdentifier"]
        vpc_id, subnets = subnet_info(c.get("DBSubnetGroup"))
        members = c.get("DBClusterMembers", [])
        classes = sorted({inst_class.get(m["DBInstanceIdentifier"], "") for m in members} - {""})
        if c.get("DBClusterInstanceClass"):
            classes = [c["DBClusterInstanceClass"]]
        sv2 = c.get("ServerlessV2ScalingConfiguration")
        rows.append({
            "key": make_key(acct.name, region, kind, "cluster", cid),
            "account": acct.name, "account_id": account_id, "region": region,
            "kind": kind, "role": "cluster", "id": cid, "arn": c.get("DBClusterArn"),
            "engine": c.get("Engine"), "engine_version": c.get("EngineVersion"),
            "class": ", ".join(classes) + (f' (Serverless v2 {sv2["MinCapacity"]}~{sv2["MaxCapacity"]} ACU)' if sv2 else ""),
            "spec": ", ".join(sorted({specs.get(x, "") for x in classes} - {""})),
            "status": c.get("Status"),
            "endpoint": c.get("Endpoint"), "reader_endpoint": c.get("ReaderEndpoint"), "port": c.get("Port"),
            "extra_endpoints": [e["Endpoint"] for e in cluster_eps
                                if e.get("DBClusterIdentifier") == cid and e.get("EndpointType") == "CUSTOM"],
            "storage": storage_str(c), "multi_az": c.get("MultiAZ"),
            "az": ", ".join(c.get("AvailabilityZones", [])),
            "vpc_id": vpc_id, "vpc_name": vpc_names.get(vpc_id, ""), "subnet_group": c.get("DBSubnetGroup"),
            "subnets": subnets, "security_groups": sgs(c.get("VpcSecurityGroups")),
            "public": None, "encrypted": c.get("StorageEncrypted"),
            "backup_retention": c.get("BackupRetentionPeriod"),
            "log_exports": c.get("EnabledCloudwatchLogsExports", []),
            "parameter_group": c.get("DBClusterParameterGroup"),
            "members": [f'{m["DBInstanceIdentifier"]} ({"writer" if m.get("IsClusterWriter") else "reader"})' for m in members],
            "cluster_id": None, "deletion_protection": c.get("DeletionProtection"),
            "maintenance_window": c.get("PreferredMaintenanceWindow"), "backup_window": c.get("PreferredBackupWindow"),
            "auto_minor_upgrade": c.get("AutoMinorVersionUpgrade"), "ca_cert": None, "ca_valid_till": None,
            "created": c.get("ClusterCreateTime"), "tags": tags_to_dict(c.get("TagList")), "raw": c,
            "option_groups": [], "parameter_status": None, "reserved": None,
            **_common_cfg(c), **_backup_info(c, None, snaps_c.get(cid, [])),
        })

    for i in instances:
        kind = db_kind(i.get("Engine"))
        iid = i["DBInstanceIdentifier"]
        sg = i.get("DBSubnetGroup") or {}
        vpc_id = sg.get("VpcId", "")
        _, subnets = subnet_info(sg.get("DBSubnetGroupName"))
        ep = i.get("Endpoint") or {}
        rows.append({
            "key": make_key(acct.name, region, kind, "instance", iid),
            "account": acct.name, "account_id": account_id, "region": region,
            "kind": kind, "role": "instance", "id": iid, "arn": i.get("DBInstanceArn"),
            "engine": i.get("Engine"), "engine_version": i.get("EngineVersion"),
            "class": i.get("DBInstanceClass"), "spec": specs.get(i.get("DBInstanceClass", ""), ""),
            "status": i.get("DBInstanceStatus"),
            "endpoint": ep.get("Address"), "reader_endpoint": None, "port": ep.get("Port"), "extra_endpoints": [],
            "storage": storage_str(i) if not i.get("DBClusterIdentifier") or kind == "RDS" else "(클러스터 스토리지)",
            "multi_az": i.get("MultiAZ"), "az": i.get("AvailabilityZone"),
            "vpc_id": vpc_id, "vpc_name": vpc_names.get(vpc_id, ""), "subnet_group": sg.get("DBSubnetGroupName"),
            "subnets": subnets, "security_groups": sgs(i.get("VpcSecurityGroups")),
            "public": i.get("PubliclyAccessible"), "encrypted": i.get("StorageEncrypted"),
            "backup_retention": i.get("BackupRetentionPeriod"),
            "log_exports": i.get("EnabledCloudwatchLogsExports", []),
            "parameter_group": ", ".join(p["DBParameterGroupName"] for p in i.get("DBParameterGroups", [])),
            "members": [], "cluster_id": i.get("DBClusterIdentifier"),
            "deletion_protection": i.get("DeletionProtection"),
            "maintenance_window": i.get("PreferredMaintenanceWindow"), "backup_window": i.get("PreferredBackupWindow"),
            "auto_minor_upgrade": i.get("AutoMinorVersionUpgrade"), "ca_cert": i.get("CACertificateIdentifier"),
            "ca_valid_till": (i.get("CertificateDetails") or {}).get("ValidTill"),
            "created": i.get("InstanceCreateTime"), "tags": tags_to_dict(i.get("TagList")), "raw": i,
            "option_groups": [o["OptionGroupName"] + ("" if o.get("Status") == "in-sync" else f' ({o.get("Status")})')
                              for o in i.get("OptionGroupMemberships", [])],
            "parameter_status": ", ".join(p.get("ParameterApplyStatus", "") for p in i.get("DBParameterGroups", [])),
            "reserved": reserved.get(iid),
            **_common_cfg(i),
            # 클러스터 멤버의 백업·스냅샷은 클러스터 단위
            **(NO_BACKUP if i.get("DBClusterIdentifier") else
               _backup_info(i, auto_bk.get(i.get("DbiResourceId")), snaps_i.get(iid, []))),
        })
    for r in rows:
        # Aurora / DocDB / Neptune 은 공유 클러스터 볼륨이 자동 확장 → 할당 크기·자동 조정 값이 의미 없음
        if r["kind"] in ("Aurora", "DocDB", "Neptune"):
            r["allocated_storage"] = r["max_storage"] = r["storage_autoscaling"] = None
    return rows


def _ri_engine(x: str) -> str:
    x = (x or "").lower().split("(")[0].strip()
    return {"postgresql": "postgres", "aurora": "aurora-mysql"}.get(x, x)


_SIZE_FLEX = ("mysql", "mariadb", "postgres", "aurora-mysql", "aurora-postgresql")


def _norm_units(cls: str) -> float:
    """RDS 정규화 단위 (micro 0.5, small 1, medium 2, large 4, xlarge 8, Nxlarge N*8)."""
    size = cls.rsplit(".", 1)[-1]
    fixed = {"micro": 0.5, "small": 1, "medium": 2, "large": 4, "xlarge": 8}
    if size in fixed:
        return fixed[size]
    m = re.match(r"^(\d+)xlarge$", size)
    return int(m.group(1)) * 8 if m else 0


def reserved_coverage(instances: list[dict], reserved: list[dict]) -> dict[str, dict]:
    """예약 인스턴스(RI) 적용 추정. 반환: {DB 인스턴스 ID: {status, detail, ris}}.
    MySQL/MariaDB/PostgreSQL/Aurora 는 같은 패밀리 안에서 크기 유연성(정규화 단위)으로 계산한다.
    AWS 의 실제 청구 적용 순서와 다를 수 있으므로 '추정' 값이다."""
    pools: dict[tuple, dict] = {}
    for r in reserved:
        if r.get("State") != "active":
            continue
        eng, cls = _ri_engine(r.get("ProductDescription")), r["DBInstanceClass"]
        flex = eng in _SIZE_FLEX and _norm_units(cls)
        key = (eng, cls.rsplit(".", 1)[0]) if flex else (eng, cls, bool(r.get("MultiAZ")))
        units = (_norm_units(cls) * (2 if r.get("MultiAZ") else 1) if flex else 1) * r.get("DBInstanceCount", 1)
        p = pools.setdefault(key, {"left": 0, "ris": []})
        p["left"] += units
        start = r.get("StartTime")
        end = start + timedelta(seconds=r.get("Duration", 0)) if start else None
        p["ris"].append({"id": r.get("ReservedDBInstanceId"), "class": cls, "count": r.get("DBInstanceCount", 1),
                         "multi_az": r.get("MultiAZ"), "offering": r.get("OfferingType"), "end": end,
                         "engine": r.get("ProductDescription")})
    out: dict[str, dict] = {}
    for i in sorted(instances, key=lambda i: i.get("InstanceCreateTime") or datetime.min.replace(tzinfo=timezone.utc)):
        if i.get("DBInstanceStatus") in ("stopped", "deleting"):
            continue
        eng, cls = _ri_engine(i.get("Engine")), i.get("DBInstanceClass", "")
        flex = eng in _SIZE_FLEX and _norm_units(cls)
        key = (eng, cls.rsplit(".", 1)[0]) if flex else (eng, cls, bool(i.get("MultiAZ")))
        need = (_norm_units(cls) * (2 if i.get("MultiAZ") else 1)) if flex else 1
        p = pools.get(key)
        if not p or p["left"] <= 0:
            out[i["DBInstanceIdentifier"]] = {"status": "미적용", "detail": "", "ris": []}
            continue
        got = min(need, p["left"])
        p["left"] -= got
        out[i["DBInstanceIdentifier"]] = {"status": "적용" if got >= need else "부분 적용",
                                          "detail": "" if got >= need else f"{got:g}/{need:g} 정규화 단위",
                                          "ris": p["ris"]}
    return out


def _backup_info(obj: dict, auto_bk: dict | None, snaps: list[dict]) -> dict:
    """백업·스냅샷 관련 공통 필드."""
    rw = (auto_bk or {}).get("RestoreWindow") or {}
    snaps = sorted(snaps, key=lambda x: x.get("created") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return {
        "auto_backup": (obj.get("BackupRetentionPeriod") or 0) > 0,
        "earliest_restorable": obj.get("EarliestRestorableTime") or rw.get("EarliestTime"),
        "latest_restorable": obj.get("LatestRestorableTime") or rw.get("LatestTime"),
        "copy_tags_to_snapshot": obj.get("CopyTagsToSnapshot"),
        "snapshots": snaps[:30],
        "snap_manual": sum(1 for x in snaps if x["type"] == "manual"),
        "snap_auto": sum(1 for x in snaps if x["type"] == "automated"),
        "snap_latest": snaps[0]["created"] if snaps else None,
    }


NO_BACKUP = {"auto_backup": None, "earliest_restorable": None, "latest_restorable": None,
             "snapshots": [], "snap_manual": None, "snap_auto": None, "snap_latest": None}


def _snap_row(x: dict, cluster: bool) -> dict:
    return {"id": x.get("DBClusterSnapshotIdentifier" if cluster else "DBSnapshotIdentifier"),
            "type": x.get("SnapshotType"), "status": x.get("Status"),
            "created": x.get("SnapshotCreateTime"), "size": x.get("AllocatedStorage"),
            "encrypted": x.get("StorageEncrypted"), "engine_version": x.get("EngineVersion")}


def _common_cfg(obj: dict) -> dict:
    """스토리지 / 모니터링 / 계정 관련 공통 필드 (인스턴스, 클러스터 모두)."""
    mx = obj.get("MaxAllocatedStorage")
    return {
        "master_username": obj.get("MasterUsername"),
        "storage_type": obj.get("StorageType"), "allocated_storage": obj.get("AllocatedStorage"),
        "iops": obj.get("Iops"), "storage_throughput": obj.get("StorageThroughput") or None,
        "storage_autoscaling": bool(mx) if obj.get("AllocatedStorage") else None, "max_storage": mx,
        "monitoring_interval": obj.get("MonitoringInterval"),
        "pi_enabled": obj.get("PerformanceInsightsEnabled"),
        "pi_retention": obj.get("PerformanceInsightsRetentionPeriod"),
        "db_insights_mode": obj.get("DatabaseInsightsMode"),
        "iam_auth": obj.get("IAMDatabaseAuthenticationEnabled"),
    }
