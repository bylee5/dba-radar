"""Route 53 프라이빗 호스팅 영역 레코드 (글로벌 서비스: 계정당 1회 조회)."""
from __future__ import annotations

from .session import AccountSession, paginate


def collect_route53(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """반환: zone 레코드(type='zone') + 레코드 레코드(type='record') 혼합 리스트."""
    conf = settings.get("route53") or {}
    include_public = conf.get("include_public_zones", False)
    rtypes = set(conf.get("record_types") or ["A", "AAAA", "CNAME"])
    r53 = acct.client("route53", "us-east-1")
    rows = []
    for z in paginate(r53, "list_hosted_zones", "HostedZones"):
        private = z.get("Config", {}).get("PrivateZone", False)
        if not private and not include_public:
            continue
        zid = z["Id"].split("/")[-1]
        vpcs = []
        if private:
            vpcs = [f'{v["VPCId"]} ({v["VPCRegion"]})' for v in r53.get_hosted_zone(Id=zid).get("VPCs", [])]
        records = paginate(r53, "list_resource_record_sets", "ResourceRecordSets", HostedZoneId=zid)
        zone_name = z["Name"].rstrip(".")
        count = 0
        for rr in records:
            if rr["Type"] not in rtypes:
                continue
            count += 1
            alias = rr.get("AliasTarget")
            values = [alias["DNSName"].rstrip(".")] if alias else [r["Value"].rstrip(".") for r in rr.get("ResourceRecords", [])]
            rows.append({
                "type": "record", "account": acct.name, "zone_id": zid, "zone": zone_name, "private": private,
                "name": rr["Name"].rstrip(".").replace("\\052", "*"), "rtype": rr["Type"], "ttl": rr.get("TTL"),
                "alias": bool(alias), "values": values,
                "routing": rr.get("SetIdentifier", ""),
            })
        rows.append({
            "type": "zone", "account": acct.name, "zone_id": zid, "zone": zone_name, "private": private,
            "vpcs": vpcs, "record_count": count, "comment": z.get("Config", {}).get("Comment", ""),
        })
    return rows
