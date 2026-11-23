"""ECS 설치형 DB (태그 · 이름 규칙) + 그 보안그룹 규칙."""
from __future__ import annotations

import time

from ..common import guess_engine, server_db_match
from .base import PARTIAL_DENIED, base_row, par, region_safe, safe, tag_dict
from .client import AliAccount, AliError, dig, parse_time


def ecs_conf(settings: dict) -> dict:
    """alicloud.ecs_db 가 없으면 EC2 설치형 DB 규칙(ec2_db)을 그대로 사용."""
    return ((settings.get("alicloud") or {}).get("ecs_db") or settings.get("ec2_db") or {})


@region_safe
def collect_ecs(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    conf = ecs_conf(settings)
    if not (conf.get("name_patterns") or conf.get("tags")):
        return []
    found = []
    for i in acct.pages("ecs", region, "DescribeInstances", "Instances.Instance", page_size=100):
        tags = tag_dict(dig(i, "Tags.Tag"))
        reason = server_db_match({**tags, "Name": tags.get("Name") or i.get("InstanceName", "")}, conf)
        if reason:
            found.append((i, tags, reason))
    if not found:
        return []
    vpcs = {}
    try:
        vpcs = {v["VpcId"]: v.get("VpcName", "") for v in acct.pages("vpc", region, "DescribeVpcs", "Vpcs.Vpc", page_size=50)}
    except AliError as e:
        if not e.denied:
            raise
        PARTIAL_DENIED[(acct.name, "vpc:DescribeVpcs")] = time.time()
    rows, sg_ids = [], set()
    for i, tags, reason in found:
        iid = i["InstanceId"]
        name = i.get("InstanceName") or tags.get("Name") or iid
        vpc = i.get("VpcAttributes") or {}
        priv = (dig(vpc, "PrivateIpAddress.IpAddress") or dig(i, "InnerIpAddress.IpAddress") or [None])[0]
        pub = (dig(i, "PublicIpAddress.IpAddress") or [None])[0] or dig(i, "EipAddress.IpAddress") or None
        sgs = dig(i, "SecurityGroupIds.SecurityGroupId") or []
        sg_ids.update(sgs)
        tag_engine = tags.get(conf.get("engine_tag", ""), "").strip()
        engine = guess_engine(tag_engine) if tag_engine else "unknown"
        if engine == "unknown":
            engine = guess_engine(name)
        cpu, mem = i.get("Cpu"), i.get("Memory")
        rows.append(base_row(
            acct, region, "ECS", "instance", iid, match=reason, name=name,
            engine=engine, engine_version=tags.get("DBVersion", ""),
            **{"class": i.get("InstanceType") or "",
               "spec": " / ".join(x for x in [f"{cpu} vCPU" if cpu else "", f"{int(mem) / 1024:g} GiB" if mem else ""] if x)},
            status=(i.get("Status") or "").lower(), endpoint=i.get("HostName"),
            port=tags.get(conf.get("port_tag", ""), ""), private_ip=priv, public_ip=pub, public=bool(pub),
            az=i.get("ZoneId") or "", vpc_id=vpc.get("VpcId") or "", vpc_name=vpcs.get(vpc.get("VpcId") or "", ""),
            subnets=[vpc.get("VSwitchId")] if vpc.get("VSwitchId") else [],
            security_groups=list(sgs), deletion_protection=i.get("DeletionProtection"),
            created=parse_time(i.get("CreationTime")), expire_time=parse_time(i.get("ExpiredTime")),
            pay_type=i.get("InstanceChargeType"), resource_group=i.get("ResourceGroupId"), tags=tags,
            os=i.get("OSName") or "", raw={"OSName": i.get("OSName"), "OSType": i.get("OSType")}))

    def sg_detail(sid):
        a = safe(lambda: acct.call("ecs", region, "DescribeSecurityGroupAttribute", {"SecurityGroupId": sid, "Direction": "ingress"}), None)
        if a is None:
            return None
        rules = []
        for p in dig(a, "Permissions.Permission") or []:
            if p.get("Policy", "Accept").lower() != "accept" or p.get("Direction", "ingress") != "ingress":
                continue
            proto = str(p.get("IpProtocol", "")).lower()
            rng = str(p.get("PortRange") or "-1/-1")
            try:
                frm, to = (int(x) for x in rng.split("/"))
            except ValueError:
                frm, to = 0, 65535
            if proto == "all" or frm < 0:
                frm, to = 0, 65535
            proto = "-1" if proto == "all" else proto
            text = "전체 포트" if proto == "-1" or (frm, to) == (0, 65535) and proto != "tcp" else (f"TCP {frm}" if frm == to else f"TCP {frm}-{to}")
            cidrs = [c for c in (p.get("SourceCidrIp"), p.get("Ipv6SourceCidrIp")) if c]
            rules.append({"proto": proto, "from": frm, "to": to, "port_text": text, "cidrs": cidrs,
                          "prefix_lists": [p["SourcePrefixListId"]] if p.get("SourcePrefixListId") else [],
                          "sg_refs": [p["SourceGroupId"]] if p.get("SourceGroupId") else [],
                          "cidr_desc": {c: p.get("Description", "") for c in cidrs}})
        return {"_sg": True, "account": acct.name, "region": region, "id": sid,
                "name": a.get("SecurityGroupName", ""), "vpc_id": a.get("VpcId", ""), "rules": rules}

    sg_rows = [g for g in par(sg_detail, sorted(sg_ids)) if g]
    names = {g["id"]: g["name"] for g in sg_rows}
    for r in rows:
        r["security_groups"] = [f"{s} ({names.get(s, '?')})" for s in r["security_groups"]]
    return rows + sg_rows
