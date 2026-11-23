"""CloudWatch 메트릭 → 시계열 차트 데이터.

차트 하나 = 단위 하나 (이중 축 금지). 클러스터는 멤버 인스턴스별 계열로 그린다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .session import paginate


# (chart_id, 제목, 단위, [(계열명, 메트릭명, 통계)])
MANAGED_CHARTS = [
    ("cpu", "CPU 사용률", "%", [("CPU", "CPUUtilization", "Average")]),
    ("mem", "여유 메모리", "bytes", [("여유 메모리", "FreeableMemory", "Average")]),
    ("disk", "여유 스토리지", "bytes", [("여유 스토리지", "FreeStorageSpace", "Average")]),
    ("iops", "IOPS", "count/s", [("읽기", "ReadIOPS", "Average"), ("쓰기", "WriteIOPS", "Average")]),
    ("net", "네트워크 처리량", "bytes/s", [("수신", "NetworkReceiveThroughput", "Average"),
                                         ("송신", "NetworkTransmitThroughput", "Average")]),
    ("conn", "DB 연결 수", "count", [("연결", "DatabaseConnections", "Average")]),
    ("lat", "디스크 지연시간", "ms", [("읽기", "ReadLatency", "Average"), ("쓰기", "WriteLatency", "Average")]),
]
# Aurora / DocDB 인스턴스는 로컬 스토리지 지표가 다름
LOCAL_STORAGE = ("disk", "로컬 여유 스토리지", "bytes", [("로컬 여유 스토리지", "FreeLocalStorage", "Average")])

EC2_CHARTS = [
    ("cpu", "CPU 사용률", "%", [("CPU", "CPUUtilization", "Average")]),
    ("iops", "EBS IOPS", "count/s", [("읽기", "EBSReadOps", "Sum"), ("쓰기", "EBSWriteOps", "Sum")]),
    ("net", "네트워크 처리량", "bytes/s", [("수신", "NetworkIn", "Sum"), ("송신", "NetworkOut", "Sum")]),
]

# 비교 화면에서 쓸 수 있는 지표 (DB 종류가 달라도 단위가 같은 것만)
COMPARE = {
    "cpu": ("CPU 사용률", "%"),
    "iops": ("IOPS (읽기+쓰기)", "count/s"),
    "net": ("네트워크 (수신+송신)", "bytes/s"),
    "conn": ("DB 연결 수", "count"),
}


def pick_period(hours: float, ec2: bool) -> int:
    p = 60 if hours <= 3 else 300 if hours <= 24 else 900 if hours <= 72 else 3600
    return max(p, 300) if ec2 else p


def _namespace(kind: str) -> str:
    return "AWS/DocDB" if kind == "DocDB" else "AWS/RDS"


class _Batch:
    """GetMetricData 쿼리를 모아 한 번(500개 단위)에 조회."""

    def __init__(self, cw, start, end, period):
        self.cw, self.start, self.end, self.period = cw, start, end, period
        self.queries: list[dict] = []
        self.meta: dict[str, dict] = {}

    def add(self, ns, metric, dims: dict, stat, per_second=False, **meta) -> str:
        qid = f"q{len(self.queries)}"
        self.queries.append({"Id": qid, "ReturnData": True, "MetricStat": {
            "Metric": {"Namespace": ns, "MetricName": metric,
                       "Dimensions": [{"Name": k, "Value": v} for k, v in dims.items()]},
            "Period": self.period, "Stat": stat}})
        self.meta[qid] = {"per_second": per_second, **meta}
        return qid

    def run(self) -> dict[str, list]:
        out: dict[str, list] = {}
        for i in range(0, len(self.queries), 500):
            kw = {"MetricDataQueries": self.queries[i:i + 500], "StartTime": self.start, "EndTime": self.end,
                  "ScanBy": "TimestampAscending"}
            while True:
                resp = self.cw.get_metric_data(**kw)
                for r in resp["MetricDataResults"]:
                    m = self.meta[r["Id"]]
                    div = self.period if m["per_second"] else 1
                    scale = m.get("scale", 1)
                    out.setdefault(r["Id"], []).extend(
                        [int(t.timestamp() * 1000), round(v / div * scale, 4)] for t, v in zip(r["Timestamps"], r["Values"]))
                if not resp.get("NextToken"):
                    break
                kw["NextToken"] = resp["NextToken"]
        for v in out.values():
            v.sort(key=lambda p: p[0])
        return out


def _cwagent_metrics(acct, region, instance_id: str) -> list[dict]:
    cw = acct.client("cloudwatch", region)
    return paginate(cw, "list_metrics", "Metrics", Namespace="CWAgent",
                    Dimensions=[{"Name": "InstanceId", "Value": instance_id}])


def db_charts(acct, db: dict, members: list[dict], hours: float) -> dict:
    """DB 1개(또는 클러스터)의 차트 데이터."""
    region = db["region"]
    ec2 = db["kind"] == "EC2"
    period = pick_period(hours, ec2)
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    batch = _Batch(acct.client("cloudwatch", region), start, end, period)
    charts: list[dict] = []
    notes: list[str] = []

    def chart(cid, title, unit):
        c = {"id": cid, "title": title, "unit": unit, "series": []}
        charts.append(c)
        return c

    if ec2:
        dims = {"InstanceId": db["id"]}
        for cid, title, unit, metrics in EC2_CHARTS:
            c = chart(cid, title, unit)
            for name, metric, stat in metrics:
                c["series"].append({"name": name, "q": batch.add("AWS/EC2", metric, dims, stat, per_second=stat == "Sum")})
        # CloudWatch Agent (메모리 / 디스크) — Linux, Windows 지표명 모두 지원
        agent = _cwagent_metrics(acct, region, db["id"])
        mem = [m for m in agent if m["MetricName"] in ("mem_used_percent", "Memory % Committed Bytes In Use")]
        def real_disk(m):  # tmpfs, 컨테이너 overlay 등 임시 파일시스템 제외
            dd = {d["Name"]: d["Value"] for d in m["Dimensions"]}
            return (dd.get("fstype", "") not in ("tmpfs", "devtmpfs", "overlay", "squashfs", "nsfs", "proc", "sysfs")
                    and not dd.get("path", "").startswith(("/run", "/dev", "/sys", "/proc", "/snap", "/var/lib/docker",
                                                           "/var/lib/kubelet", "/boot/efi")))
        disk = [m for m in agent if m["MetricName"] == "disk_used_percent" and real_disk(m)]
        wdisk = [m for m in agent if m["MetricName"] == "LogicalDisk % Free Space"]
        if mem:
            m = mem[0]
            c = chart("mem", "메모리 사용률", "%")
            c["series"].append({"name": "메모리 사용", "q": batch.add("CWAgent", m["MetricName"],
                                {d["Name"]: d["Value"] for d in m["Dimensions"]}, "Average")})
        if disk or wdisk:
            c = chart("disk", "디스크 사용률", "%")
            for m in sorted(disk, key=lambda m: next((d["Value"] for d in m["Dimensions"] if d["Name"] == "path"), ""))[:8]:
                dd = {d["Name"]: d["Value"] for d in m["Dimensions"]}
                c["series"].append({"name": dd.get("path", "/"), "q": batch.add("CWAgent", m["MetricName"], dd, "Average")})
            for m in wdisk[:8]:
                dd = {d["Name"]: d["Value"] for d in m["Dimensions"]}
                # Windows 는 '여유 %' → 사용률로 변환해서 같은 의미로 표시
                c["series"].append({"name": dd.get("instance", "disk"), "invert": True,
                                    "q": batch.add("CWAgent", m["MetricName"], dd, "Average")})
        if not mem and not disk and not wdisk:
            notes.append("메모리 · 디스크 사용률은 CloudWatch Agent 가 설치된 EC2 에서만 볼 수 있습니다 (CWAgent 지표 없음).")
    else:
        ns = _namespace(db["kind"])
        insts = members if db["role"] == "cluster" else [db]
        cluster_mode = db["role"] == "cluster"
        local = db["kind"] in ("Aurora", "DocDB")
        defs = [LOCAL_STORAGE if (cid == "disk" and local) else (cid, t, u, m) for cid, t, u, m in MANAGED_CHARTS]
        for cid, title, unit, metrics in defs:
            c = chart(cid, title, unit)
            for inst in insts:
                dims = {"DBInstanceIdentifier": inst["id"]}
                for name, metric, stat in metrics:
                    scale = 1000 if unit == "ms" else 1
                    label = (f'{inst["id"]} {name}' if len(metrics) > 1 else inst["id"]) if cluster_mode else name
                    c["series"].append({"name": label, "q": batch.add(ns, metric, dims, stat, scale=scale)})
        if local and db["role"] == "cluster":
            c = chart("volume", "클러스터 볼륨 사용량", "bytes")
            c["series"].append({"name": "사용량", "q": batch.add(ns, "VolumeBytesUsed",
                                                              {"DBClusterIdentifier": db["id"]}, "Average")})
        if cluster_mode and len(insts) > 4:
            notes.append("클러스터 멤버가 많아 계열이 많습니다. 멤버 인스턴스 상세 화면에서 개별로 보는 것이 더 읽기 쉽습니다.")

    data = batch.run()
    for c in charts:
        for s in c["series"]:
            pts = data.get(s.pop("q"), [])
            if s.pop("invert", False):
                pts = [[t, round(100 - v, 4)] for t, v in pts]
            s["points"] = pts
        # 계열이 8개를 넘으면 앞의 8개만 (색상 슬롯 고정)
        c["series"] = c["series"][:8]
        c["empty"] = not any(s["points"] for s in c["series"])
    return {"charts": charts, "period": period, "start": int(start.timestamp() * 1000),
            "end": int(end.timestamp() * 1000), "notes": notes}


def compare_series(acct, region: str, dbs: list[dict], metric: str, hours: float) -> list[dict]:
    """같은 계정/리전의 여러 DB 를 한 지표로 비교. 반환: [{key, name, points}]."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    period = pick_period(hours, ec2=True)  # EC2 와 섞이므로 5분 이상
    batch = _Batch(acct.client("cloudwatch", region), start, end, period)
    plan = []
    for d in dbs:
        ec2 = d["kind"] == "EC2"
        if metric == "conn" and ec2:
            continue
        if ec2:
            dims, ns = {"InstanceId": d["id"]}, "AWS/EC2"
            names = {"cpu": [("CPUUtilization", "Average")], "iops": [("EBSReadOps", "Sum"), ("EBSWriteOps", "Sum")],
                     "net": [("NetworkIn", "Sum"), ("NetworkOut", "Sum")]}[metric]
        else:
            dims, ns = {"DBInstanceIdentifier": d["id"]}, _namespace(d["kind"])
            names = {"cpu": [("CPUUtilization", "Average")], "iops": [("ReadIOPS", "Average"), ("WriteIOPS", "Average")],
                     "net": [("NetworkReceiveThroughput", "Average"), ("NetworkTransmitThroughput", "Average")],
                     "conn": [("DatabaseConnections", "Average")]}[metric]
        qs = [batch.add(ns, m, dims, st, per_second=st == "Sum") for m, st in names]
        plan.append((d, qs))
    data = batch.run()
    out = []
    for d, qs in plan:
        acc: dict[int, float] = {}
        for q in qs:
            for t, v in data.get(q, []):
                acc[t] = acc.get(t, 0) + v  # 읽기+쓰기, 수신+송신 합산
        pts = sorted([t, round(v, 4)] for t, v in acc.items())
        out.append({"key": d["key"], "name": d["label"], "account": d["account"], "region": d["region"],
                    "kind": d["kind"], "points": pts})
    return out


# --------------------------------------------------------------------------- DMS
DMS_INSTANCE_CHARTS = [
    ("cpu", "CPU 사용률", "%", [("CPU", "CPUUtilization", "Average")]),
    ("mem", "여유 메모리", "bytes", [("여유 메모리", "FreeableMemory", "Average")]),
    ("swap", "스왑 사용량", "bytes", [("스왑", "SwapUsage", "Average")]),
    ("disk", "여유 스토리지", "bytes", [("여유 스토리지", "FreeStorageSpace", "Average")]),
    ("iops", "IOPS", "count/s", [("읽기", "ReadIOPS", "Average"), ("쓰기", "WriteIOPS", "Average")]),
    ("net", "네트워크 처리량", "bytes/s", [("수신", "NetworkReceiveThroughput", "Average"),
                                         ("송신", "NetworkTransmitThroughput", "Average")]),
]
DMS_TASK_LATENCY = [("lat_src", "CDC 지연 (소스 → 복제 인스턴스)", "CDCLatencySource"),
                    ("lat_tgt", "CDC 지연 (복제 인스턴스 → 타깃)", "CDCLatencyTarget")]
DMS_TASK_CHARTS = [
    ("lat", "CDC 지연", "s", [("소스", "CDCLatencySource", "Average"), ("타깃", "CDCLatencyTarget", "Average")]),
    ("rows", "CDC 처리량 (행)", "count/s", [("소스", "CDCThroughputRowsSource", "Average"),
                                         ("타깃", "CDCThroughputRowsTarget", "Average")]),
    ("incoming", "적용 대기 중인 변경", "count", [("대기", "CDCIncomingChanges", "Average")]),
    ("fl", "전체 로드 처리량 (행)", "count/s", [("소스", "FullLoadThroughputRowsSource", "Average"),
                                           ("타깃", "FullLoadThroughputRowsTarget", "Average")]),
    ("tmem", "태스크 메모리 사용량", "bytes", [("사용", "MemoryUsageBytes", "Average")]),
]


def _finish(batch, charts, top=8):
    data = batch.run()
    notes = []
    for c in charts:
        for s in c["series"]:
            s["points"] = data.get(s.pop("q"), [])
        if len(c["series"]) > top:  # 최대값이 큰 상위 계열만 (색상 슬롯 8개)
            n = len(c["series"])
            c["series"] = sorted(c["series"], key=lambda s: -max((v for _, v in s["points"]), default=-1))[:top]
            notes.append(f'{c["title"]}: 태스크 {n}개 중 최대값이 큰 상위 {top}개만 표시합니다.')
        c["empty"] = not any(s["points"] for s in c["series"])
    return notes


def dms_instance_charts(acct, region: str, inst_id: str, task_names: dict[str, str], hours: float) -> dict:
    """복제 인스턴스 지표 + 태스크별 CDC 지연. task_names: {태스크 리소스 ID: 표시 이름}"""
    period = pick_period(hours, ec2=True)
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    batch = _Batch(acct.client("cloudwatch", region), start, end, period)
    dims = {"ReplicationInstanceIdentifier": inst_id}
    charts = []
    for cid, title, unit, metrics in DMS_INSTANCE_CHARTS:
        charts.append({"id": cid, "title": title, "unit": unit, "series": [
            {"name": n, "q": batch.add("AWS/DMS", m, dims, st)} for n, m, st in metrics]})
    for cid, title, metric in DMS_TASK_LATENCY:
        charts.append({"id": cid, "title": title, "unit": "s", "series": [
            {"name": name, "q": batch.add("AWS/DMS", metric, {**dims, "ReplicationTaskIdentifier": rid}, "Average")}
            for rid, name in task_names.items()]})
    notes = _finish(batch, charts)
    return {"charts": charts, "period": period, "start": int(start.timestamp() * 1000),
            "end": int(end.timestamp() * 1000), "notes": notes}


def dms_task_charts(acct, region: str, inst_id: str, task_rid: str, hours: float) -> dict:
    period = pick_period(hours, ec2=True)
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    batch = _Batch(acct.client("cloudwatch", region), start, end, period)
    dims = {"ReplicationInstanceIdentifier": inst_id, "ReplicationTaskIdentifier": task_rid}
    charts = [{"id": cid, "title": title, "unit": unit, "series": [
        {"name": n, "q": batch.add("AWS/DMS", m, dims, st)} for n, m, st in metrics]}
        for cid, title, unit, metrics in DMS_TASK_CHARTS]
    notes = _finish(batch, charts)
    return {"charts": charts, "period": period, "start": int(start.timestamp() * 1000),
            "end": int(end.timestamp() * 1000), "notes": notes}
