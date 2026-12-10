"""PolarDB 클러스터 + 노드."""
from __future__ import annotations

from .base import base_row, par, region_safe, safe, tag_dict, whitelist_sg
from .client import AliAccount, dig, parse_time


@region_safe
def collect_polardb(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    clusters = acct.pages("polardb", region, "DescribeDBClusters", "Items.DBCluster")
    if not clusters:
        return []

    def detail(c):
        cid = c["DBClusterId"]
        eps = safe(lambda: dig(acct.call("polardb", region, "DescribeDBClusterEndpoints", {"DBClusterId": cid}),
                                 "Items"), []) or []
        attr = safe(lambda: acct.call("polardb", region, "DescribeDBClusterAttribute", {"DBClusterId": cid}), {}) or {}
        wl = safe(lambda: dig(acct.call("polardb", region, "DescribeDBClusterAccessWhitelist", {"DBClusterId": cid}),
                                "Items.DBClusterIPArray"), None)  # None = 권한 없음
        bk = safe(lambda: acct.call("polardb", region, "DescribeBackupPolicy", {"DBClusterId": cid}), {}) or {}
        return c, eps, attr, wl, bk

    rows = []
    for c, eps, attr, wl, bk in par(detail, clusters):
        cid = c["DBClusterId"]
        addrs = [(e, a) for e in eps for a in (dig(e, "AddressItems") or [])]
        priv = [(e, a) for e, a in addrs if a.get("NetType") == "Private"]
        pub = [a for e, a in addrs if a.get("NetType") == "Public"]

        def pick(kind_):
            return next((a for e, a in priv if e.get("EndpointType") == kind_), None)
        primary = pick("Primary") or pick("Cluster") or (priv[0][1] if priv else {})
        cluster_ep = pick("Cluster")
        port = (primary or {}).get("Port") or (cluster_ep or {}).get("Port")
        ips = [x for g in wl or [] if g.get("DBClusterIPArrayAttribute") != "hidden"
               for x in str(g.get("SecurityIps") or "").split(",") if x]
        nodes = dig(c, "DBNodes.DBNode") or attr.get("DBNodes") or []
        engine = {"mysql": "polardb-mysql", "postgresql": "polardb-postgresql", "oracle": "polardb-oracle"}.get(
            (c.get("DBType") or "").lower(), (c.get("DBType") or "").lower())
        common = dict(engine=engine, engine_version=attr.get("DBMinorVersion") or c.get("DBVersion") or "",
                      vpc_id=c.get("VpcId") or "", subnets=[c.get("VSwitchId")] if c.get("VSwitchId") else [],
                      security_groups=[f"wl:{cid} (IP 화이트리스트)"], public=bool(pub), whitelist=ips,
                      tags=tag_dict(dig(c, "Tags.Tag")), pay_type=c.get("PayType"), resource_group=c.get("ResourceGroupId"),
                      expire_time=parse_time(c.get("ExpireTime")))
        rows.append(base_row(
            acct, region, "PolarDB", "cluster", cid, name=c.get("DBClusterDescription") or None,
            **{"class": ", ".join(sorted({n.get("DBNodeClass", "") for n in nodes} - {""}))},
            status=(c.get("DBClusterStatus") or "").lower(),
            endpoint=(cluster_ep or primary or {}).get("ConnectionString"),
            reader_endpoint=next((a.get("ConnectionString") for e, a in priv
                                  if e.get("EndpointType") == "Custom" and "ReadOnly" in str(e.get("ReadWriteMode"))), None),
            port=port, extra_endpoints=[a["ConnectionString"] for e, a in addrs if a.get("ConnectionString")
                                        and a.get("ConnectionString") not in ((cluster_ep or {}).get("ConnectionString"),)],
            public_ip=(pub[0].get("IPAddress") if pub else None),
            storage=f'{round(int(c["StorageUsed"]) / 1024 ** 3)} GiB 사용' if str(c.get("StorageUsed") or "").isdigit() else "(공유 스토리지)",
            multi_az=len({n.get("ZoneId") for n in nodes}) > 1, az=c.get("ZoneId") or "",
            members=[f'{n["DBNodeId"]} ({"writer" if n.get("DBNodeRole") == "Writer" else "reader"})' for n in nodes],
            deletion_protection=bool(c.get("DeletionLock")) if c.get("DeletionLock") is not None else None,
            maintenance_window=attr.get("MaintainTime"),
            backup_retention=int(bk["DataLevel1BackupRetentionPeriod"]) if str(bk.get("DataLevel1BackupRetentionPeriod") or "").isdigit() else None,
            backup_window=bk.get("PreferredBackupTime"), created=parse_time(c.get("CreateTime")),
            raw={"DBType": c.get("DBType"), "Category": c.get("Category"), "StorageUsed": c.get("StorageUsed")}, **common))
        for n in nodes:
            rows.append(base_row(
                acct, region, "PolarDB", "instance", n["DBNodeId"],
                **{"class": n.get("DBNodeClass") or ""}, status=(n.get("DBNodeStatus") or c.get("DBClusterStatus") or "").lower(),
                endpoint=None, port=port, storage="(클러스터 스토리지)", az=n.get("ZoneId") or "",
                cluster_id=cid, raw={"DBNodeRole": n.get("DBNodeRole")},
                **{**common, "security_groups": [], "tags": {}}))
        if wl is not None:
            rows.append(whitelist_sg(acct, region, cid, port, ips, "PolarDB IP 화이트리스트"))
    return rows
