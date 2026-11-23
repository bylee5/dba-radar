"""ApsaraDB for MongoDB."""
from __future__ import annotations

from .base import base_row, par, region_safe, safe, tag_dict, whitelist_sg
from .client import AliAccount, dig, parse_time


@region_safe
def collect_mongo(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    items = acct.pages("mongo", region, "DescribeDBInstances", "DBInstances.DBInstance", page_size=100)
    if not items:
        return []

    def detail(i):
        iid = i["DBInstanceId"]
        if i.get("DBInstanceType") == "sharding":
            addrs = safe(lambda: dig(acct.call("mongo", region, "DescribeShardingNetworkAddress", {"DBInstanceId": iid}),
                                       "NetworkAddresses.NetworkAddress"), []) or []
            addrs = [{"ConnectionDomain": a.get("NetworkAddress"), "ConnectionPort": a.get("Port"),
                      "NetworkType": a.get("NetworkType"), "IPAddress": a.get("IPAddress"), "Role": a.get("Role")} for a in addrs]
        else:
            addrs = safe(lambda: dig(acct.call("mongo", region, "DescribeReplicaSetRole", {"DBInstanceId": iid}),
                                       "ReplicaSets.ReplicaSet"), []) or []
        ips = safe(lambda: acct.call("mongo", region, "DescribeSecurityIps", {"DBInstanceId": iid}), None)  # None = 권한 없음
        bk = safe(lambda: acct.call("mongo", region, "DescribeBackupPolicy", {"DBInstanceId": iid}), {}) or {}
        return i, addrs, ips, bk

    rows = []
    for i, addrs, ipr, bk in par(detail, items):
        iid = i["DBInstanceId"]
        wl_ok, ipr = ipr is not None, ipr or {}
        priv = [a for a in addrs if a.get("NetworkType") in ("VPC", "Classic", "Private")]
        pub = [a for a in addrs if a.get("NetworkType") == "Public"]
        ep = next((a for a in priv if str(a.get("ReplicaSetRole") or a.get("Role") or "").lower() in ("primary", "mongos")),
                  priv[0] if priv else {})
        port = ep.get("ConnectionPort")
        ips = [x for g in dig(ipr, "SecurityIpGroups.SecurityIpGroup") or []
               if g.get("SecurityIpGroupAttribute") != "hidden" for x in str(g.get("SecurityIpList") or "").split(",") if x] \
            or [x for x in str(ipr.get("SecurityIps") or "").split(",") if x]
        rows.append(base_row(
            acct, region, "AliMongo", "instance", iid, name=i.get("DBInstanceDescription") or None,
            engine="mongodb", engine_version=i.get("EngineVersion") or "",
            **{"class": i.get("DBInstanceClass") or "",
               "spec": {"replicate": "복제 세트", "sharding": "샤딩", "serverless": "서버리스"}.get(i.get("DBInstanceType"), i.get("DBInstanceType") or "")},
            status=(i.get("DBInstanceStatus") or "").lower(),
            endpoint=ep.get("ConnectionDomain"), port=port,
            extra_endpoints=[a["ConnectionDomain"] for a in addrs if a is not ep and a.get("ConnectionDomain")],
            private_ip=ep.get("IPAddress"), public=bool(pub), public_ip=(pub[0].get("IPAddress") if pub else None),
            storage=f'{i["DBInstanceStorage"]} GiB' if i.get("DBInstanceStorage") else "",
            allocated_storage=i.get("DBInstanceStorage"), az=i.get("ZoneId") or "",
            vpc_id=i.get("VPCId") or i.get("VpcId") or "", subnets=[i.get("VSwitchId")] if i.get("VSwitchId") else [],
            security_groups=[f"wl:{iid} (IP 화이트리스트)"], whitelist=ips,
            backup_retention=int(bk["BackupRetentionPeriod"]) if str(bk.get("BackupRetentionPeriod") or "").isdigit() else None,
            backup_window=bk.get("PreferredBackupTime"), created=parse_time(i.get("CreationTime")),
            expire_time=parse_time(i.get("ExpireTime")), pay_type=i.get("ChargeType"),
            resource_group=i.get("ResourceGroupId"), tags=tag_dict(dig(i, "Tags.Tag")),
            raw={"DBInstanceType": i.get("DBInstanceType"), "StorageEngine": i.get("StorageEngine")}))
        if wl_ok:
            rows.append(whitelist_sg(acct, region, iid, port, ips, "MongoDB IP 화이트리스트"))
    return rows
