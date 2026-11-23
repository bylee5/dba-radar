"""알리바바 내부 도메인(PrivateZone) · 로드밸런서(CLB · ALB · NLB) — AWS Route 53 · ELB 와 같은 행 형식.

PrivateZone 은 글로벌 서비스라 계정당 한 번만 조회한다 (GLOBAL). 레코드 값(연결 주소 · IP)은
Service 의 도메인 매칭이 DB 엔드포인트 · IP 와 비교한다 (AWS 와 같은 코드).
로드밸런서 백엔드는 ECS 인스턴스 ID 또는 IP → Service 가 ECS 설치형 DB · IP 와 연결한다.
"""
from __future__ import annotations

from .base import par, region_safe, safe
from .client import CLOUD, AliAccount, dig


# --------------------------------------------------------------------------- PrivateZone
def collect_dns(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    zones = acct.pages("pvtz", None, "DescribeZones", "Zones.Zone", page_size=100)
    rows = []
    for z in zones:
        zid, zname = z.get("ZoneId"), (z.get("ZoneName") or "").rstrip(".")
        if z.get("IsPtr"):
            continue  # 역방향(PTR) 영역은 제외
        info = safe(lambda: acct.call("pvtz", None, "DescribeZoneInfo", {"ZoneId": zid}), {}) or {}
        vpcs = [f'{v.get("VpcId")} ({v.get("RegionId")})' for v in dig(info, "BindVpcs.Vpc") or []]
        recs = acct.pages("pvtz", None, "DescribeZoneRecords", "Records.Record", {"ZoneId": zid}, page_size=100)
        for r in recs:
            rr = r.get("Rr") or "@"
            name = zname if rr == "@" else f"{rr}.{zname}"
            rows.append({"type": "record", "account": acct.name, "cloud": CLOUD, "zone_id": zid, "zone": zname,
                         "private": True, "name": name, "rtype": r.get("Type") or "", "ttl": r.get("Ttl"),
                         "alias": False, "values": [str(r.get("Value") or "").rstrip(".")], "routing": ""})
        rows.append({"type": "zone", "account": acct.name, "cloud": CLOUD, "zone_id": zid, "zone": zname, "private": True,
                     "vpcs": vpcs, "record_count": z.get("RecordCount", len(recs)), "comment": z.get("Remark") or ""})
    return rows


# --------------------------------------------------------------------------- 로드밸런서
def _scheme(address_type: str) -> str:
    return "internet-facing" if str(address_type or "").lower() == "internet" else "internal"


def _health(status: str) -> str:
    s = str(status or "").lower()
    return {"normal": "healthy", "available": "healthy", "abnormal": "unhealthy", "unavailable": "unhealthy"}.get(s, s)


def _lb_row(acct, region, lb_id, name, lb_type, scheme, dns, state, vpc, listeners, tg_id, tg_name, proto, target_type, targets):
    return {"account": acct.name, "region": region, "cloud": CLOUD, "lb_name": name or lb_id, "lb_arn": lb_id,
            "lb_type": lb_type, "scheme": scheme, "dns": dns or "", "lb_state": str(state or "").lower(), "vpc_id": vpc or "",
            "listeners": listeners, "tg_name": tg_name, "tg_arn": tg_id, "tg_protocol": proto, "tg_port": None,
            "target_type": target_type, "targets": targets}


def _clb(acct: AliAccount, region: str) -> list[dict]:
    lbs = acct.pages("slb", region, "DescribeLoadBalancers", "LoadBalancers.LoadBalancer", page_size=100)

    def one(lb):
        lid = lb["LoadBalancerId"]
        attr = safe(lambda: acct.call("slb", region, "DescribeLoadBalancerAttribute", {"LoadBalancerId": lid}), {}) or {}
        hs = safe(lambda: acct.call("slb", region, "DescribeHealthStatus", {"LoadBalancerId": lid}), {}) or {}
        health = {b.get("ServerId"): b for b in dig(hs, "BackendServers.BackendServer") or []}
        listeners = sorted(f'{x.get("ListenerProtocol", "").upper()}:{x.get("ListenerPort")}'
                           for x in dig(attr, "ListenerPortsAndProtocol.ListenerPortAndProtocol") or [])
        targets = []
        for b in dig(attr, "BackendServers.BackendServer") or []:
            h = health.get(b.get("ServerId")) or {}
            targets.append({"id": b.get("ServerId"), "port": h.get("Port"), "az": None,
                            "health": _health(h.get("ServerHealthStatus")), "reason": ""})
        return _lb_row(acct, region, lid, lb.get("LoadBalancerName"), "clb", _scheme(lb.get("AddressType")),
                       lb.get("Address"), lb.get("LoadBalancerStatus"), lb.get("VpcId"), listeners, "", "", "", "instance", targets)
    return par(one, lbs)


def _v2(acct: AliAccount, region: str, product: str) -> list[dict]:
    """ALB · NLB: 로드밸런서 + 서버 그룹(백엔드) — 서버 그룹마다 한 행 (AWS 대상 그룹과 같음)."""
    lbs = {lb["LoadBalancerId"]: lb for lb in acct.token_pages(product, region, "ListLoadBalancers", "LoadBalancers")}
    if not lbs:
        return []
    groups = acct.token_pages(product, region, "ListServerGroups", "ServerGroups")
    rows, used = [], set()

    def servers(g):
        return safe(lambda: acct.token_pages(product, region, "ListServerGroupServers", "Servers",
                                             {"ServerGroupId": g["ServerGroupId"]}), []) or []
    for g, svs in zip(groups, par(servers, groups)):
        ids = g.get("RelatedLoadBalancerIds") or []
        ttype = "ip" if str(g.get("ServerGroupType") or "").lower() == "ip" else "instance"
        targets = [{"id": (sv.get("ServerIp") if ttype == "ip" else sv.get("ServerId")) or sv.get("ServerId"),
                    "port": sv.get("Port"), "az": sv.get("ZoneId"), "health": _health(sv.get("Status")), "reason": ""}
                   for sv in svs]
        for lid in ids:
            lb = lbs.get(lid)
            if not lb:
                continue
            used.add(lid)
            rows.append(_lb_row(acct, region, lid, lb.get("LoadBalancerName"), product, _scheme(lb.get("AddressType")),
                                lb.get("DNSName"), lb.get("LoadBalancerStatus"), lb.get("VpcId"), [],
                                g["ServerGroupId"], g.get("ServerGroupName") or "", g.get("Protocol") or "", ttype, targets))
    for lid, lb in lbs.items():  # 서버 그룹이 없는 LB 도 목록에
        if lid not in used:
            rows.append(_lb_row(acct, region, lid, lb.get("LoadBalancerName"), product, _scheme(lb.get("AddressType")),
                                lb.get("DNSName"), lb.get("LoadBalancerStatus"), lb.get("VpcId"), [], "", "", "", "instance", []))
    return rows


@region_safe
def collect_lb(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    rows = _clb(acct, region)
    for product in ("alb", "nlb"):  # 리전에서 지원하지 않거나 권한이 없으면 그 제품만 건너뜀
        rows += safe(lambda p=product: _v2(acct, region, p), []) or []
    return rows
