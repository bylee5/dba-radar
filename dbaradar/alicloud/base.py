"""알리바바 수집기 공통: 리전 미지원 처리, 세부 조회 권한 없음 기록, 공통 행, IP 화이트리스트 → 접근 허용 규칙."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from ..common import make_key
from .client import CLOUD, AliAccount, AliError


def tag_dict(lst) -> dict:
    """[{TagKey, TagValue}] 또는 [{Key, Value}] → dict"""
    out = {}
    for t in lst or []:
        k = t.get("TagKey", t.get("Key"))
        if k is not None:
            out[k] = t.get("TagValue", t.get("Value", ""))
    return out


def region_safe(fn):
    """리전에서 제품 미지원이면 빈 목록 (조회 실패로 표시하지 않음)."""
    def wrap(acct, region, settings):
        try:
            return fn(acct, region, settings)
        except AliError as e:
            if e.unsupported or e.code == "Endpoint.NotFound":
                return []
            raise
    wrap.__name__ = fn.__name__
    return wrap


def par(fn, items, workers=8):
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(fn, items))


# 세부 조회(속성 · 네트워크 · 백업 · 화이트리스트 등) 권한이 없는 API: {(계정, "제품:API"): 마지막 시각}
PARTIAL_DENIED: dict[tuple[str, str], float] = {}


def partial_denied(account: str | None = None, max_age: float = 6 * 3600) -> list[str]:
    now = time.time()
    return sorted({api for (a, api), t in PARTIAL_DENIED.items() if (account is None or a == account) and now - t < max_age})


def safe(fn, default=None):
    try:
        return fn()
    except AliError as e:
        if e.denied:
            PARTIAL_DENIED[(e.account, e.api or e.code)] = time.time()
        return default
    except Exception:  # noqa: BLE001
        return default


def base_row(acct: AliAccount, region: str, kind: str, role: str, ident: str, **kw) -> dict:
    row = {
        "cloud": CLOUD, "match": "", "key": make_key(acct.name, region, kind, role, ident),
        "account": acct.name, "account_id": acct.account_id, "region": region,
        "kind": kind, "role": role, "id": ident, "name": None, "arn": None,
        "engine": "", "engine_version": "", "class": "", "spec": "", "status": "",
        "endpoint": None, "reader_endpoint": None, "port": None, "extra_endpoints": [],
        "private_ip": None, "public_ip": None, "storage": "", "multi_az": None, "az": "",
        "vpc_id": "", "vpc_name": "", "subnet_group": None, "subnets": [], "security_groups": [],
        "public": False, "encrypted": None, "backup_retention": None, "log_exports": [],
        "parameter_group": None, "members": [], "cluster_id": None, "deletion_protection": None,
        "maintenance_window": None, "backup_window": None, "auto_minor_upgrade": None,
        "ca_cert": None, "ca_valid_till": None, "created": None, "tags": {}, "raw": {},
        "option_groups": [], "parameter_status": None, "reserved": None,
        "master_username": None, "storage_type": None, "allocated_storage": None, "iops": None,
        "storage_throughput": None, "storage_autoscaling": None, "max_storage": None,
        "monitoring_interval": None, "pi_enabled": None, "pi_retention": None, "db_insights_mode": None,
        "iam_auth": None, "auto_backup": None, "earliest_restorable": None, "latest_restorable": None,
        "snapshots": [], "snap_manual": None, "snap_auto": None, "snap_latest": None,
        "expire_time": None, "pay_type": None, "resource_group": None, "whitelist": [],
    }
    row.update(kw)
    return row


def whitelist_sg(acct: AliAccount, region: str, db_id: str, port, ips: list[str], label: str) -> dict:
    """IP 화이트리스트 → 보안그룹 규칙 형식 (접속 검사 sg_allows 로 평가)."""
    cidrs = []
    for ip in ips:
        ip = ip.strip()
        if not ip or ip.startswith("::"):
            continue
        if ip == "0.0.0.0" or ip == "0.0.0.0/0":
            cidrs.append("0.0.0.0/0")
        elif "/" in ip:
            cidrs.append(ip)
        elif ip.count(".") == 3:
            cidrs.append(ip + "/32")
    try:
        p = int(port)
        frm, to, text = p, p, f"TCP {p}"
    except (TypeError, ValueError):
        frm, to, text = 0, 65535, "DB 포트"
    return {"_sg": True, "account": acct.name, "region": region, "id": f"wl:{db_id}", "name": label,
            "vpc_id": "", "rules": [{"proto": "tcp", "from": frm, "to": to, "port_text": text, "cidrs": cidrs,
                                     "prefix_lists": [], "sg_refs": [], "cidr_desc": {}}]}


def ips_from_groups(groups: list[dict], key: str = "SecurityIPList") -> list[str]:
    out = []
    for g in groups or []:
        out += [x for x in str(g.get(key) or g.get("SecurityIpList") or "").split(",") if x]
    return out
