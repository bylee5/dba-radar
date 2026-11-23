"""ELB(ALB · NLB · GWLB · Classic): 대상 그룹 · 등록 인스턴스."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from .session import AccountSession, paginate


def collect_elb(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """로드밸런서의 대상 그룹(ALB/NLB/GWLB) 또는 Classic LB 1개 = 1행. 대상 목록과 헬스 상태 포함."""
    rows: list[dict] = []
    v2 = acct.client("elbv2", region)
    lbs = {lb["LoadBalancerArn"]: lb for lb in paginate(v2, "describe_load_balancers", "LoadBalancers")}
    if lbs:
        listeners: dict[str, list[dict]] = {}
        for arn in lbs:
            listeners[arn] = paginate(v2, "describe_listeners", "Listeners", LoadBalancerArn=arn)
        tgs = [tg for tg in paginate(v2, "describe_target_groups", "TargetGroups")
               if tg.get("LoadBalancerArns")]  # LB 에 연결되지 않은 대상 그룹 제외
        with ThreadPoolExecutor(max_workers=8) as ex:
            healths = list(ex.map(lambda tg: v2.describe_target_health(
                TargetGroupArn=tg["TargetGroupArn"])["TargetHealthDescriptions"], tgs))
        for tg, health in zip(tgs, healths):
            targets = [{"id": h["Target"]["Id"], "port": h["Target"].get("Port"),
                        "az": h["Target"].get("AvailabilityZone"),
                        "health": h.get("TargetHealth", {}).get("State", ""),
                        "reason": h.get("TargetHealth", {}).get("Description") or h.get("TargetHealth", {}).get("Reason", "")}
                       for h in health]
            for lb_arn in tg["LoadBalancerArns"]:
                lb = lbs.get(lb_arn)
                if not lb:
                    continue
                ports = sorted({f'{l["Protocol"]}:{l["Port"]}' for l in listeners.get(lb_arn, [])
                                if any(a.get("TargetGroupArn") == tg["TargetGroupArn"]
                                       or any(t.get("TargetGroupArn") == tg["TargetGroupArn"]
                                              for t in (a.get("ForwardConfig") or {}).get("TargetGroups", []))
                                       for a in l.get("DefaultActions", []))})
                rows.append({
                    "account": acct.name, "region": region,
                    "lb_name": lb["LoadBalancerName"], "lb_arn": lb_arn, "lb_type": lb.get("Type", ""),
                    "scheme": lb.get("Scheme", ""), "dns": lb.get("DNSName", ""),
                    "lb_state": lb.get("State", {}).get("Code", ""), "vpc_id": lb.get("VpcId", ""),
                    "listeners": ports,
                    "tg_name": tg["TargetGroupName"], "tg_arn": tg["TargetGroupArn"],
                    "tg_protocol": tg.get("Protocol", ""), "tg_port": tg.get("Port"),
                    "target_type": tg.get("TargetType", ""), "targets": targets,
                })
    clb = acct.client("elb", region)
    for lb in paginate(clb, "describe_load_balancers", "LoadBalancerDescriptions"):
        health = {}
        if lb.get("Instances"):
            for h in clb.describe_instance_health(LoadBalancerName=lb["LoadBalancerName"])["InstanceStates"]:
                health[h["InstanceId"]] = h
        ls = [x["Listener"] for x in lb.get("ListenerDescriptions", [])]
        rows.append({
            "account": acct.name, "region": region,
            "lb_name": lb["LoadBalancerName"], "lb_arn": lb["LoadBalancerName"], "lb_type": "classic",
            "scheme": lb.get("Scheme", ""), "dns": lb.get("DNSName", ""), "lb_state": "", "vpc_id": lb.get("VPCId", ""),
            "listeners": sorted(f'{l["Protocol"]}:{l["LoadBalancerPort"]}' for l in ls),
            "tg_name": "", "tg_arn": "", "tg_protocol": "", "tg_port": ls[0]["InstancePort"] if ls else None,
            "target_type": "instance",
            "targets": [{"id": i["InstanceId"], "port": ls[0]["InstancePort"] if ls else None, "az": None,
                         "health": (health.get(i["InstanceId"]) or {}).get("State", "").lower(),
                         "reason": (health.get(i["InstanceId"]) or {}).get("Description", "")}
                        for i in lb.get("Instances", [])],
        })
    return rows
