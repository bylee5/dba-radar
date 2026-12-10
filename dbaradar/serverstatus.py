"""서버 상태 — DB 서버(인스턴스)마다 지금의 CPU · 메모리 · /data · 연결 수.

출처
- AWS RDS · Aurora · DocDB: CloudWatch (CPUUtilization · FreeableMemory · FreeStorageSpace · DatabaseConnections,
  Aurora · DocDB 의 데이터는 클러스터 VolumeBytesUsed — 용량이 자동으로 늘어나 % 가 없음)
- AWS EC2 설치형: CloudWatch CPUUtilization + CloudWatch Agent(mem_used_percent · disk_used_percent path=/data)
- 알리바바 RDS · PolarDB · ECS: CloudMonitor DescribeMetricLast (지표 이름은 설정 server_status.ali_metrics 로 바꿀 수 있음)
- 사내 VM: vCenter (vim25) 의 quickStats(CPU · 활성 메모리)와 VMware Tools 가 알려 주는 게스트 디스크(/data)

값이 없는 칸은 None 으로 두고 why[칸] 에 이유를 적는다. 연결 수는 서버마다 최대치가 달라 색을 칠하지 않는다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from .aws import metrics as mx
from .aws.session import paginate

FIELDS = ("cpu", "mem", "data", "conn")
RANK = {"bad": 3, "warn": 2, "ok": 1, "na": 0}
AWS_MANAGED = ("RDS", "Aurora", "DocDB")
GIB = 1024 ** 3

# 알리바바 CloudMonitor 지표 (네임스페이스 · 인스턴스 칸 이름 · 칸별 지표 이름). 설정으로 덮어쓸 수 있다.
ALI_METRICS = {
    "AliRDS": {"namespace": "acs_rds_dashboard", "id": "instanceId", "cpu": "CpuUsage", "mem": "MemoryUsage",
               "data": "DiskUsage", "conn": {"mysql": "MySQL_ThreadsConnected", "mariadb": "MySQL_ThreadsConnected"},
               "conn_pct": "ConnectionUsage"},
    "PolarDB": {"namespace": "acs_polardb", "id": "nodeId", "cpu": "cluster_cpu_utilization",
                "mem": "cluster_memory_utilization", "conn": "cluster_total_connections"},
    "ECS": {"namespace": "acs_ecs_dashboard", "id": "instanceId", "cpu": "CPUUtilization",
            "mem": "memory_usedutilization", "data": "diskusage_utilization"},
}


def settings(cfg: dict) -> dict:
    s = (cfg or {}).get("server_status") or {}
    ali = {k: dict(v) for k, v in ALI_METRICS.items()}
    for k, v in (s.get("ali_metrics") or {}).items():
        ali.setdefault(k, {}).update(v or {})
    return {"warn": float(s.get("warn", 60)), "bad": float(s.get("bad", 80)),
            # 화면에서 '바뀐 칸'으로 표시할 기준: 사용률은 %p 차이, 연결 수 · 용량은 이전 값 대비 % 변화
            "change_pp": float(s.get("change_pp", 5)), "change_rel": float(s.get("change_rel", 20)),
            "data_path": str(s.get("data_path") or "/data"), "ali": ali}


def level(v, st: dict) -> str:
    if v is None:
        return "na"
    return "bad" if v >= st["bad"] else "warn" if v >= st["warn"] else "ok"


def gib_of(spec: str | None) -> float | None:
    """'2 vCPU / 16 GiB' → 16."""
    m = re.search(r"([\d.]+)\s*GiB", spec or "")
    return float(m.group(1)) if m else None


def targets(snap: dict) -> list[dict]:
    """타일로 보여 줄 서버: 인스턴스 단위 DB (클러스터 행 제외)."""
    return [d for d in snap["dbs"] if d["role"] == "instance"]


def new_tile(d: dict) -> dict:
    cloud = d.get("cloud") or ("vm" if d["kind"] == "VM" else "aws")
    stopped = str(d.get("status") or "").lower() in ("stopped", "stopping", "suspended", "poweredoff", "powered_off")
    return {"key": d["key"], "name": d.get("label") or d["id"], "id": d["id"], "account": d["account"],
            "region": d["region"], "kind": d["kind"], "cloud": cloud, "engine": d.get("engine") or "",
            "spec": d.get("spec") or "", "stopped": stopped,
            "cpu": None, "mem": None, "data": None, "conn": None, "conn_pct": None, "why": {}}


def set_why(t: dict, field: str, msg: str) -> None:
    if t.get(field) is None:
        t["why"].setdefault(field, msg)


def finish(t: dict, st: dict) -> dict:
    """칸별 색과 서버 전체 색(가장 나쁜 칸)을 정한다."""
    data_pct = (t["data"] or {}).get("pct")
    t["lv"] = {"cpu": level(t["cpu"], st), "mem": level(t["mem"], st), "data": level(data_pct, st), "conn": "na"}
    if t["stopped"]:
        t["level"] = "stopped"
    else:
        worst = max(t["lv"].values(), key=lambda x: RANK[x])
        t["level"] = worst if worst != "na" else ("na" if t["conn"] is None else "ok")
    for f in FIELDS:
        if f == "data":
            if not t["data"]:
                set_why(t, f, "값 없음")
        elif t[f] is None and not (f == "conn" and t["conn_pct"] is not None):
            set_why(t, f, "값 없음")
    return t


def summary(tiles: list[dict]) -> dict:
    out = {"bad": 0, "warn": 0, "ok": 0, "na": 0, "stopped": 0, "total": len(tiles)}
    for t in tiles:
        out[t["level"]] = out.get(t["level"], 0) + 1
    return out


def sort_key(t: dict) -> tuple:
    """서버 순서는 고정 (이름순 → 계정 · 리전) — 값이 바뀌어도 타일 자리는 그대로, 칸 색만 바뀐다.
    CPU 값이 없는 서버(지표 없음 · 꺼짐 · 조회 실패)는 맨 아래에 모은다."""
    return (t["cpu"] is None, t["name"].lower(), t["account"], t["region"], t["key"])


# --------------------------------------------------------------------------- AWS (CloudWatch)
def _agent_index(cw, metric: str) -> dict:
    """CWAgent 지표를 InstanceId 별로: {iid: [dims, ...]} (리전당 한 번 조회)."""
    out: dict = {}
    for m in paginate(cw, "list_metrics", "Metrics", Namespace="CWAgent", MetricName=metric):
        dims = {d["Name"]: d["Value"] for d in m.get("Dimensions", [])}
        if dims.get("InstanceId"):
            out.setdefault(dims["InstanceId"], []).append(dims)
    return out


def aws_collect(acct, region: str, dbs: list[dict], st: dict, cluster_of=None, now=None) -> list[dict]:
    """같은 계정 · 리전의 AWS 서버들. 지표는 5분 간격의 가장 최근 값 (드물게 올라오는 클러스터 볼륨 지표도 잡도록 최근 3시간에서).

    GetMetricData 요금은 지표 수 기준이라 구간을 넓혀도 비용은 같다."""
    cw = acct.client("cloudwatch", region)
    end = now or datetime.now(timezone.utc)
    batch = mx._Batch(cw, end - timedelta(hours=3), end, 300)
    tiles, plan = [], []          # plan: (tile, 칸, 쿼리 id, 변환 함수)
    clusters: dict[str, str] = {}  # Aurora · DocDB 클러스터 → VolumeBytesUsed 쿼리 (클러스터당 한 번)
    agent_mem = agent_disk = None
    for d in dbs:
        t = new_tile(d)
        tiles.append(t)
        if d["kind"] in AWS_MANAGED:
            ns, dims = mx._namespace(d["kind"]), {"DBInstanceIdentifier": d["id"]}
            plan.append((t, "cpu", batch.add(ns, "CPUUtilization", dims, "Average"), None))
            plan.append((t, "conn", batch.add(ns, "DatabaseConnections", dims, "Average"), round))
            total = gib_of(d.get("spec"))
            if total:
                plan.append((t, "mem", batch.add(ns, "FreeableMemory", dims, "Average"),
                             lambda v, total=total: max(0.0, 100 * (1 - v / (total * GIB)))))
            else:
                t["why"]["mem"] = "인스턴스 메모리 크기를 몰라 % 를 낼 수 없음"
            if d["kind"] == "RDS":
                alloc = d.get("allocated_storage")
                if alloc:
                    plan.append((t, "data", batch.add(ns, "FreeStorageSpace", dims, "Average"),
                                 lambda v, alloc=alloc: {"pct": max(0.0, 100 * (1 - v / (alloc * GIB))),
                                                         "used": alloc * GIB - v, "total": alloc * GIB, "path": "스토리지"}))
                else:
                    t["why"]["data"] = "할당 스토리지 크기를 모름"
            elif d.get("cluster_id"):
                cid = d["cluster_id"]
                if cid not in clusters:
                    clusters[cid] = batch.add(ns, "VolumeBytesUsed", {"DBClusterIdentifier": cid}, "Average")
                plan.append((t, "data", clusters[cid], lambda v: {"pct": None, "used": v, "total": None, "path": "클러스터 볼륨"}))
                t["why"]["data_pct"] = f"{d['kind']} 는 스토리지가 자동으로 늘어나 사용률(%)이 없습니다 — 사용량만 표시"
        elif d["kind"] == "EC2":
            plan.append((t, "cpu", batch.add("AWS/EC2", "CPUUtilization", {"InstanceId": d["id"]}, "Average"), None))
            if agent_mem is None:
                agent_mem, agent_disk = _agent_index(cw, "mem_used_percent"), _agent_index(cw, "disk_used_percent")
            mem = agent_mem.get(d["id"])
            if mem:
                plan.append((t, "mem", batch.add("CWAgent", "mem_used_percent", mem[0], "Average"), None))
            else:
                t["why"]["mem"] = "CloudWatch Agent 메모리 지표(mem_used_percent)가 없음"
            disk = [x for x in agent_disk.get(d["id"], []) if x.get("path") == st["data_path"]]
            if disk:
                plan.append((t, "data", batch.add("CWAgent", "disk_used_percent", disk[0], "Average"),
                             lambda v: {"pct": v, "used": None, "total": None, "path": st["data_path"]}))
            else:
                t["why"]["data"] = f"CloudWatch Agent 디스크 지표에 {st['data_path']} 경로가 없음"
            t["why"]["conn"] = "EC2 설치형은 CloudWatch 에 연결 수 지표가 없음"
    data = batch.run() if batch.queries else {}
    for t, field, q, fn in plan:
        pts = data.get(q) or []
        if not pts:
            continue
        v = pts[-1][1]
        t[field] = fn(v) if fn else v
    for t in tiles:
        finish(t, st)
    return tiles


# --------------------------------------------------------------------------- 알리바바 (CloudMonitor)
def _ali_last(acct, region: str, namespace: str, metric: str) -> list[dict]:
    """DescribeMetricLast: 리전 안 모든 인스턴스의 마지막 값 (Dimensions 없이 한 번에, NextToken 페이지)."""
    out, token = [], None
    for _ in range(20):
        p = {"Namespace": namespace, "MetricName": metric, "Length": "1000"}
        if token:
            p["NextToken"] = token
        r = acct.call("cms", region, "DescribeMetricLast", p)
        if str(r.get("Code", "200")) != "200" and r.get("Success") is False:
            raise RuntimeError(f"{r.get('Code')}: {r.get('Message')}")
        pts = r.get("Datapoints") or []
        out += json.loads(pts) if isinstance(pts, str) else pts
        token = r.get("NextToken")
        if not token:
            break
    return out


def _val(p: dict):
    for k in ("Average", "Value", "Maximum"):
        if p.get(k) is not None:
            return float(p[k])
    return None


def ali_collect(acct, region: str, dbs: list[dict], st: dict, cluster_of=None) -> list[dict]:
    tiles = []
    cache: dict = {}

    def last(ns, metric):
        if (ns, metric) not in cache:
            try:
                cache[(ns, metric)] = (_ali_last(acct, region, ns, metric), None)
            except Exception as e:  # noqa: BLE001 - 지표 하나가 안 돼도 나머지는 보여 준다
                cache[(ns, metric)] = ([], f"{metric}: {type(e).__name__}: {e}"[:160])
        return cache[(ns, metric)]

    def pick(rows, key, ident, t, field, metric, err):
        hit = [p for p in rows if str(p.get(key)) == ident]
        if not hit:
            t["why"][field] = err or f"CloudMonitor {metric} 값이 없음"
        return hit

    for d in dbs:
        t = new_tile(d)
        tiles.append(t)
        m = st["ali"].get(d["kind"])
        if not m:
            t["why"]["cpu"] = "이 유형은 지표를 지원하지 않음"
            finish(t, st)
            continue
        ns, key = m["namespace"], m.get("id", "instanceId")
        for field in ("cpu", "mem"):
            if not m.get(field):
                continue
            rows, err = last(ns, m[field])
            hit = pick(rows, key, d["id"], t, field, m[field], err)
            if hit:
                t[field] = _val(hit[0])
        if d["kind"] == "ECS" and m.get("data"):
            rows, err = last(ns, m["data"])
            hit = pick(rows, key, d["id"], t, "data", m["data"], err)
            mounted = [p for p in hit if p.get("mountpoint") == st["data_path"]]
            if mounted:
                p = mounted[0]
                t["data"] = {"pct": _val(p), "used": None, "total": None, "path": st["data_path"]}
            elif hit:  # 마운트 경로가 없으면 장치 중 가장 높은 사용률
                p = max(hit, key=lambda x: _val(x) or 0)
                t["data"] = {"pct": _val(p), "used": None, "total": None, "path": p.get("device") or p.get("mountpoint") or "disk"}
                t["why"]["data_pct"] = f"지표에 마운트 경로가 없어 장치({t['data']['path']}) 중 가장 높은 사용률"
        elif d["kind"] == "AliRDS" and m.get("data"):
            rows, err = last(ns, m["data"])
            hit = pick(rows, key, d["id"], t, "data", m["data"], err)
            if hit:
                pct, alloc = _val(hit[0]), d.get("allocated_storage")
                t["data"] = {"pct": pct, "used": alloc * GIB * pct / 100 if alloc and pct is not None else None,
                             "total": alloc * GIB if alloc else None, "path": "스토리지"}
        elif d["kind"] == "PolarDB":
            c = (cluster_of or {}).get(d.get("cluster_id"))
            used = ((c or {}).get("raw") or {}).get("StorageUsed")
            if used:
                t["data"] = {"pct": None, "used": float(used), "total": None, "path": "클러스터 스토리지"}
                t["why"]["data_pct"] = "PolarDB 는 스토리지가 자동으로 늘어나 사용률(%)이 없습니다 — 사용량만 표시"
            else:
                t["why"]["data"] = "클러스터 스토리지 사용량을 모름"
        conn = m.get("conn")
        if isinstance(conn, dict):
            conn = conn.get((d.get("engine") or "").lower())
        if conn:
            rows, err = last(ns, conn)
            hit = pick(rows, key, d["id"], t, "conn", conn, err)
            if hit and _val(hit[0]) is not None:
                t["conn"] = round(_val(hit[0]))
        if t["conn"] is None and m.get("conn_pct"):
            rows, err = last(ns, m["conn_pct"])
            hit = [p for p in rows if str(p.get(key)) == d["id"]]
            if hit:
                t["conn_pct"] = _val(hit[0])
                t["why"].pop("conn", None)
        if t["conn"] is None and t["conn_pct"] is None:
            t["why"].setdefault("conn", "ECS 설치형은 CloudMonitor 에 연결 수 지표가 없음" if d["kind"] == "ECS"
                                 else "연결 수 지표가 없음")
        finish(t, st)
    return tiles


# --------------------------------------------------------------------------- 사내 VM (vCenter)
def vm_collect(stats: dict, dbs: list[dict], st: dict) -> list[dict]:
    """stats: vmware.VimClient.vm_stats() 결과 {moref: {...}}."""
    tiles = []
    for d in dbs:
        t = new_tile(d)
        tiles.append(t)
        s = stats.get(d["id"])
        if not s:
            t["why"]["cpu"] = "vCenter 에서 이 VM 의 상태를 받지 못함"
        elif s.get("power") and s["power"] != "poweredOn":
            t["stopped"] = True
            t["why"]["cpu"] = "전원이 꺼져 있음"
        else:
            if s.get("cpu_mhz") is not None and s.get("cpu_max_mhz"):
                t["cpu"] = min(100.0, 100 * s["cpu_mhz"] / s["cpu_max_mhz"])
            if s.get("mem_mb") is not None and s.get("mem_total_mb"):
                t["mem"] = min(100.0, 100 * s["mem_mb"] / s["mem_total_mb"])
            disk = next((x for x in s.get("disks", []) if x.get("path") == st["data_path"]), None)
            if disk and disk.get("capacity"):
                used = disk["capacity"] - (disk.get("free") or 0)
                t["data"] = {"pct": 100 * used / disk["capacity"], "used": used, "total": disk["capacity"],
                             "path": st["data_path"]}
            elif s.get("disks"):
                t["why"]["data"] = f"게스트 디스크에 {st['data_path']} 가 없음 ({', '.join(x['path'] for x in s['disks'][:4])})"
            else:
                t["why"]["data"] = "게스트 디스크 정보 없음 (VMware Tools 필요)"
            t["why"]["mem_note"] = "vCenter 활성(active) 게스트 메모리 기준"
        t["why"]["conn"] = "사내 VM 은 연결 수를 수집하지 않음 (DB 에 직접 접속해야 알 수 있음)"
        finish(t, st)
    return tiles


# --------------------------------------------------------------------------- 전체
def collect(svc, snap: dict, st: dict, vim_factory=None) -> dict:
    """모든 서버의 상태. 반환: {tiles, errors, at}. 계정 · 리전(vCenter)별로 나눠 병렬 조회."""
    servers = targets(snap)
    cluster_of = {d["id"]: d for d in snap["dbs"] if d["role"] == "cluster"}
    groups: dict = {}
    for d in servers:
        cloud = d.get("cloud") or ("vm" if d["kind"] == "VM" else "aws")
        groups.setdefault((cloud, d["account"], d["region"]), []).append(d)

    def run(g, items):
        cloud, account, region = g
        if cloud == "aws":
            return aws_collect(svc._acct(account), region, items, st, cluster_of)
        if cloud == "ali":
            acct = svc.ali_acct(account)
            if acct is None:
                raise KeyError(f"unknown account: {account}")
            return ali_collect(acct, region, items, st, cluster_of)
        vc = next((v for v in svc.vcenters if v["name"] == account), None)
        if vc is None:
            raise KeyError(f"unknown vCenter: {account}")
        from . import vmware
        client = (vim_factory or vmware.VimClient)(vc)
        return vm_collect(client.vm_stats(), items, st)

    tiles, errors = [], []
    futs = [(g, items, svc.pool.submit(run, g, items)) for g, items in groups.items()]
    for g, items, f in futs:
        try:
            tiles += f.result()
        except Exception as e:  # noqa: BLE001 - 한 곳이 실패해도 나머지는 보여 준다
            errors.append(f"{g[1]} / {g[2]}: {type(e).__name__}: {e}"[:300])
            for d in items:
                t = new_tile(d)
                t["why"]["cpu"] = "조회 실패"
                tiles.append(finish(t, st))
    tiles.sort(key=sort_key)
    return {"tiles": tiles, "errors": errors, "at": datetime.now(timezone.utc)}
