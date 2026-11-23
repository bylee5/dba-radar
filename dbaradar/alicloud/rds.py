"""ApsaraDB RDS (MySQL · PostgreSQL · SQL Server · MariaDB)."""
from __future__ import annotations

from .base import base_row, par, region_safe, safe, tag_dict, whitelist_sg
from .client import AliAccount, dig, parse_time


@region_safe
def collect_rds(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    items = acct.pages("rds", region, "DescribeDBInstances", "Items.DBInstance")
    if not items:
        return []

    def detail(i):
        iid = i["DBInstanceId"]
        attr = (safe(lambda: dig(acct.call("rds", region, "DescribeDBInstanceAttribute", {"DBInstanceId": iid}),
                                   "Items.DBInstanceAttribute"), []) or [{}])[0]
        net = safe(lambda: dig(acct.call("rds", region, "DescribeDBInstanceNetInfo", {"DBInstanceId": iid}),
                                 "DBInstanceNetInfos.DBInstanceNetInfo"), []) or []
        wl = safe(lambda: dig(acct.call("rds", region, "DescribeDBInstanceIPArrayList", {"DBInstanceId": iid}),
                                "Items.DBInstanceIPArray"), None)  # None = 권한 없음
        bk = safe(lambda: acct.call("rds", region, "DescribeBackupPolicy", {"DBInstanceId": iid}), {}) or {}
        return i, attr, net, wl, bk

    rows = []
    for i, attr, net, wl, bk in par(detail, items):
        iid = i["DBInstanceId"]
        priv = [n for n in net if n.get("IPType") in ("Private", "Inner")]
        pub = [n for n in net if n.get("IPType") == "Public"]
        ep = (priv[0] if priv else (net[0] if net else {}))
        port = ep.get("Port") or attr.get("Port")
        ips = [x for g in wl or [] if g.get("DBInstanceIPArrayAttribute") != "hidden"
               for x in str(g.get("SecurityIPList") or "").split(",") if x]
        master = i.get("MasterInstanceId")
        role_txt = {"Primary": "", "Readonly": "읽기 전용", "Guard": "재해 복구", "Temp": "임시"}.get(i.get("DBInstanceType"), "")
        engine = (i.get("Engine") or "").lower()
        rows.append(base_row(
            acct, region, "AliRDS", "instance", iid,
            name=i.get("DBInstanceDescription") or None,
            engine={"sqlserver": "sqlserver", "postgresql": "postgres"}.get(engine, engine),
            engine_version=attr.get("EngineVersion") or i.get("EngineVersion") or "",
            **{"class": i.get("DBInstanceClass") or "",
               "spec": " / ".join(x for x in [f'{attr["DBInstanceCPU"]} vCPU' if attr.get("DBInstanceCPU") else "",
                                              f'{int(attr["DBInstanceMemory"]) / 1024:g} GiB' if attr.get("DBInstanceMemory") else "",
                                              role_txt] if x)},
            status=(i.get("DBInstanceStatus") or "").lower(),
            endpoint=ep.get("ConnectionString") or attr.get("ConnectionString"), port=port,
            extra_endpoints=[n["ConnectionString"] for n in net if n is not ep and n.get("ConnectionString")],
            private_ip=ep.get("IPAddress"), public_ip=(pub[0].get("IPAddress") if pub else None),
            public=bool(pub), storage=" / ".join(x for x in [f'{attr["DBInstanceStorage"]} GiB' if attr.get("DBInstanceStorage") else "",
                                                             attr.get("DBInstanceStorageType") or ""] if x),
            allocated_storage=attr.get("DBInstanceStorage"), storage_type=attr.get("DBInstanceStorageType"),
            multi_az=(i.get("Category") or attr.get("Category")) in ("HighAvailability", "AlwaysOn", "Finance", "cluster"),
            az=i.get("ZoneId") or "", vpc_id=i.get("VpcId") or "", subnets=[i.get("VSwitchId")] if i.get("VSwitchId") else [],
            security_groups=[f"wl:{iid} (IP 화이트리스트)"],
            backup_retention=int(bk["BackupRetentionPeriod"]) if str(bk.get("BackupRetentionPeriod") or "").isdigit() else None,
            backup_window=bk.get("PreferredBackupTime"), maintenance_window=attr.get("MaintainTime"),
            deletion_protection=attr.get("DeletionProtection"), auto_minor_upgrade=(attr.get("AutoUpgradeMinorVersion") == "Auto") if attr.get("AutoUpgradeMinorVersion") else None,
            created=parse_time(i.get("CreateTime")), expire_time=parse_time(i.get("ExpireTime")),
            pay_type=i.get("PayType"), resource_group=i.get("ResourceGroupId"),
            cluster_id=None, master_instance=master, whitelist=ips,
            tags=tag_dict(dig(i, "Tags.Tag")), raw={"Category": i.get("Category"), "DBInstanceType": i.get("DBInstanceType"),
                                                  "MasterInstanceId": master, "LockMode": i.get("LockMode")},
        ))
        if wl is not None:
            rows.append(whitelist_sg(acct, region, iid, port, ips, "RDS IP 화이트리스트"))
    return rows
