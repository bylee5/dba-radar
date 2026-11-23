"""EC2: 설치형 DB 서버 찾기, 보안그룹 규칙(접속 검사용), VPC · 인스턴스 타입 이름."""
from __future__ import annotations

from botocore.exceptions import ClientError

from ..common import guess_engine, make_key, server_db_match, tags_to_dict
from .session import AccountSession, paginate


def vpc_and_sg_names(acct: AccountSession, region: str) -> tuple[dict, dict]:
    ec2 = acct.client("ec2", region)
    vpcs = {v["VpcId"]: tags_to_dict(v.get("Tags")).get("Name", "") for v in paginate(ec2, "describe_vpcs", "Vpcs")}
    sgs = {g["GroupId"]: g["GroupName"] for g in paginate(ec2, "describe_security_groups", "SecurityGroups")}
    return vpcs, sgs


def instance_type_specs(acct: AccountSession, region: str, types: set[str]) -> dict:
    """EC2 인스턴스 타입 → 'N vCPU / M GiB'. RDS 클래스(db.r6g.large)는 db. 을 떼고 조회."""
    ec2 = acct.client("ec2", region)
    wanted = sorted({t.removeprefix("db.") for t in types if t and t != "db.serverless"})
    out: dict[str, str] = {}

    def fill(resp):
        for it in resp.get("InstanceTypes", []):
            vcpu = it.get("VCpuInfo", {}).get("DefaultVCpus")
            mem = it.get("MemoryInfo", {}).get("SizeInMiB", 0) / 1024
            out[it["InstanceType"]] = f"{vcpu} vCPU / {mem:g} GiB"

    for i in range(0, len(wanted), 100):
        chunk = wanted[i:i + 100]
        try:
            fill(ec2.describe_instance_types(InstanceTypes=chunk))
        except ClientError:
            for t in chunk:  # 존재하지 않는 타입이 섞여 있으면 개별 조회
                try:
                    fill(ec2.describe_instance_types(InstanceTypes=[t]))
                except ClientError:
                    pass
    return {t: out.get(t.removeprefix("db."), "") for t in types if t}


def collect_ec2_db(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    conf = settings.get("ec2_db") or {}
    if not (conf.get("name_patterns") or conf.get("tags")):
        return []
    ec2 = acct.client("ec2", region)
    state = {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}
    found: dict[str, dict] = {}
    for r in paginate(ec2, "describe_instances", "Reservations", Filters=[state]):
        for inst in r["Instances"]:
            reason = server_db_match(tags_to_dict(inst.get("Tags")), conf)
            if reason:
                inst["_match"] = reason
                found[inst["InstanceId"]] = inst
    if not found:
        return []

    vol_ids = [m["Ebs"]["VolumeId"] for i in found.values() for m in i.get("BlockDeviceMappings", []) if "Ebs" in m]
    volumes: dict[str, dict] = {}
    for n in range(0, len(vol_ids), 200):
        for v in paginate(ec2, "describe_volumes", "Volumes", VolumeIds=vol_ids[n:n + 200]):
            volumes[v["VolumeId"]] = v
    vpc_names = {v["VpcId"]: tags_to_dict(v.get("Tags")).get("Name", "") for v in paginate(ec2, "describe_vpcs", "Vpcs")}
    specs = instance_type_specs(acct, region, {i["InstanceType"] for i in found.values()})
    account_id = acct.account_id

    rows = []
    for iid, i in found.items():
        tags = tags_to_dict(i.get("Tags"))
        name = tags.get("Name", iid)
        vols = [volumes[m["Ebs"]["VolumeId"]] for m in i.get("BlockDeviceMappings", [])
                if "Ebs" in m and m["Ebs"]["VolumeId"] in volumes]
        storage = ", ".join(f'{v["Size"]} GiB {v["VolumeType"]}' + (f' {v["Iops"]} IOPS' if v.get("Iops") else "")
                            for v in vols)
        tag_engine = tags.get(conf.get("engine_tag", ""), "").strip()
        engine = guess_engine(tag_engine) if tag_engine else "unknown"
        if engine == "unknown":
            engine = guess_engine(name)
        rows.append({
            "match": i.get("_match", ""),
            "key": make_key(acct.name, region, "EC2", "instance", iid),
            "account": acct.name, "account_id": account_id, "region": region,
            "kind": "EC2", "role": "instance", "id": iid, "name": name,
            "arn": f"arn:aws:ec2:{region}:{account_id}:instance/{iid}",
            "engine": engine, "engine_version": tags.get("DBVersion", ""),
            "class": i["InstanceType"], "spec": specs.get(i["InstanceType"], ""),
            "status": i["State"]["Name"],
            "endpoint": i.get("PrivateDnsName"), "reader_endpoint": None,
            "port": tags.get(conf.get("port_tag", ""), ""), "extra_endpoints": [],
            "private_ip": i.get("PrivateIpAddress"), "public_ip": i.get("PublicIpAddress"),
            "storage": storage, "multi_az": None, "az": i.get("Placement", {}).get("AvailabilityZone"),
            "vpc_id": i.get("VpcId", ""), "vpc_name": vpc_names.get(i.get("VpcId", ""), ""),
            "subnet_group": None, "subnets": [i.get("SubnetId", "")],
            "security_groups": [f'{g["GroupId"]} ({g["GroupName"]})' for g in i.get("SecurityGroups", [])],
            "public": bool(i.get("PublicIpAddress")),
            "encrypted": all(v.get("Encrypted") for v in vols) if vols else None,
            "backup_retention": None, "log_exports": [], "parameter_group": None,
            "members": [], "cluster_id": None, "deletion_protection": i.get("DisableApiTermination"),
            "maintenance_window": None, "backup_window": None, "auto_minor_upgrade": None,
            "ca_cert": None, "ca_valid_till": None,
            "created": i.get("LaunchTime"), "tags": tags, "raw": i,
            "os": i.get("PlatformDetails") or ("Windows" if i.get("Platform") == "windows" else ""),
        })
    return rows


def collect_sg_rules(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    ec2 = acct.client("ec2", region)
    rows = []
    for g in paginate(ec2, "describe_security_groups", "SecurityGroups"):
        rules = []
        for p in g.get("IpPermissions", []):
            proto = str(p.get("IpProtocol", ""))
            frm, to = p.get("FromPort", 0), p.get("ToPort", 65535)
            if proto == "-1":
                frm, to = 0, 65535
            port_text = "전체 포트" if proto == "-1" else (f"TCP {frm}" if frm == to else f"TCP {frm}-{to}")
            cidr_desc = {x["CidrIp"]: x.get("Description", "") for x in p.get("IpRanges", [])}
            cidr_desc.update({x["CidrIpv6"]: x.get("Description", "") for x in p.get("Ipv6Ranges", [])})
            rules.append({"proto": proto, "from": frm, "to": to, "port_text": port_text,
                          "cidrs": [x["CidrIp"] for x in p.get("IpRanges", [])] + [x["CidrIpv6"] for x in p.get("Ipv6Ranges", [])],
                          "prefix_lists": [x["PrefixListId"] for x in p.get("PrefixListIds", [])],
                          "sg_refs": [x.get("GroupId") for x in p.get("UserIdGroupPairs", [])],
                          "cidr_desc": cidr_desc})
        rows.append({"account": acct.name, "region": region, "id": g["GroupId"], "name": g.get("GroupName", ""),
                     "vpc_id": g.get("VpcId", ""), "rules": rules})
    return rows
