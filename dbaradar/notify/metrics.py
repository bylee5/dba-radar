"""지표 임계값 알림 (CloudWatch).

규칙 = {"id", "name", "metric", "op": ">=" | "<=", "threshold", "minutes": 평균 낼 기간, "kinds": [대상 유형],
        "accounts": [계정 패턴], "severity": warn | bad, "enabled"}
점검 주기(metric_interval_minutes)마다 대상 DB 의 최근 N분 평균을 읽어 기준을 넘으면 알림 (종류 'metrics').
기본 규칙은 모두 꺼져 있다 (켜진 규칙 · '지표 임계값' 을 받는 경로가 없으면 CloudWatch 를 조회하지 않음).
알림을 보낼 때 그 시간대의 오류 로그 · 슬로 쿼리를 함께 붙인다 (logs_attach.py).

대상: AWS 관리형 DB 인스턴스(RDS · Aurora 멤버 · DocumentDB · Neptune)와 EC2 설치형 DB.
  알리바바 · VM 은 아직 지표를 수집하지 않는다.
비용: CloudWatch GetMetricData 는 '요청한 지표 수' 로 과금(1,000개당 약 $0.01) → 화면에 예상 비용을 표시한다.
"""
from __future__ import annotations

import fnmatch
import re
from datetime import datetime, timedelta, timezone

from ..terms import cloud_of

GB = 1024 ** 3
MB = 1024 ** 2

# 지표 정의: 이름, 단위, 기본 조건, AWS 지표 (관리형 / EC2). 합산할 지표가 여럿이면 더한다.
#   stat: Average(값) · Sum(기간 합 → 초당으로 나눔)
METRICS = {
    "cpu": {"name": "CPU 사용률", "unit": "%", "op": ">=", "rds": [("CPUUtilization", "Average")],
            "ec2": [("CPUUtilization", "Average")]},
    "mem_used": {"name": "메모리 사용률", "unit": "%", "op": ">=", "rds": [("FreeableMemory", "Average")],
                 "ec2": [("mem_used_percent", "Average", "CWAgent")], "note": "관리형: 인스턴스 메모리 대비 · EC2: CloudWatch Agent 필요"},
    "mem_free": {"name": "여유 메모리", "unit": "MB", "op": "<=", "rds": [("FreeableMemory", "Average")], "ec2": []},
    "disk_used": {"name": "디스크 사용률", "unit": "%", "op": ">=", "rds": [("FreeStorageSpace", "Average")], "ec2": [],
                  "note": "RDS 인스턴스(할당 스토리지 기준) · Aurora/DocDB 공유 스토리지 제외"},
    "iops": {"name": "IOPS (읽기+쓰기)", "unit": "IOPS", "op": ">=", "rds": [("ReadIOPS", "Average"), ("WriteIOPS", "Average")],
             "ec2": [("EBSReadOps", "Sum"), ("EBSWriteOps", "Sum")]},
    "net": {"name": "네트워크 (수신+송신)", "unit": "MB/s", "op": ">=",
            "rds": [("NetworkReceiveThroughput", "Average"), ("NetworkTransmitThroughput", "Average")],
            "ec2": [("NetworkIn", "Sum"), ("NetworkOut", "Sum")]},
    "conn": {"name": "DB 연결 수", "unit": "개", "op": ">=", "rds": [("DatabaseConnections", "Average")], "ec2": []},
    "replica_lag": {"name": "복제 지연 (읽기 복제본)", "unit": "초", "op": ">=", "rds": [("ReplicaLag", "Average")], "ec2": []},
}
TARGET_KINDS = ("RDS", "Aurora", "DocDB", "Neptune", "EC2")

# 기본 규칙은 모두 꺼짐 — 비용(CloudWatch GetMetricData)을 고려해 필요한 규칙만 화면에서 켠다
DEFAULT_RULES = [
    {"id": "cpu80", "name": "CPU 80% 이상", "metric": "cpu", "op": ">=", "threshold": 80, "minutes": 10,
     "kinds": list(TARGET_KINDS), "accounts": ["*"], "severity": "warn", "enabled": False},
    {"id": "mem90", "name": "메모리 부족 (사용률 90% 이상)", "metric": "mem_used", "op": ">=", "threshold": 90, "minutes": 10,
     "kinds": list(TARGET_KINDS), "accounts": ["*"], "severity": "warn", "enabled": False},
    {"id": "disk80", "name": "디스크 80% 이상", "metric": "disk_used", "op": ">=", "threshold": 80, "minutes": 10,
     "kinds": ["RDS"], "accounts": ["*"], "severity": "warn", "enabled": False},
    {"id": "disk90", "name": "디스크 90% 이상", "metric": "disk_used", "op": ">=", "threshold": 90, "minutes": 10,
     "kinds": ["RDS"], "accounts": ["*"], "severity": "bad", "enabled": False},
    {"id": "iops", "name": "IOPS 3000 이상", "metric": "iops", "op": ">=", "threshold": 3000, "minutes": 10,
     "kinds": list(TARGET_KINDS), "accounts": ["*"], "severity": "warn", "enabled": False},
    {"id": "net", "name": "네트워크 100MB/s 이상", "metric": "net", "op": ">=", "threshold": 100, "minutes": 10,
     "kinds": list(TARGET_KINDS), "accounts": ["*"], "severity": "warn", "enabled": False},
]
GETMETRICDATA_PRICE_PER_1000 = 0.01  # USD (리전마다 조금 다를 수 있음)


def _mem_gib(spec: str | None) -> float | None:
    m = re.search(r"([\d.]+)\s*GiB", spec or "")
    return float(m.group(1)) if m else None


def targets(dbs: list[dict]) -> list[dict]:
    """지표를 볼 수 있는 DB: AWS · 실행 중 · 인스턴스(클러스터 행 제외)."""
    out = []
    for d in dbs:
        if cloud_of(d) != "aws" or d["kind"] not in TARGET_KINDS or d.get("role") == "cluster":
            continue
        if str(d.get("status") or "").lower() not in ("available", "running", "backing-up", "modifying", "storage-optimization"):
            continue
        out.append(d)
    return out


def applies(rule: dict, d: dict) -> bool:
    if not rule.get("enabled", True) or d["kind"] not in (rule.get("kinds") or TARGET_KINDS):
        return False
    if not any(fnmatch.fnmatchcase(d["account"], str(p)) for p in (rule.get("accounts") or ["*"])):
        return False
    m = rule["metric"]
    if m == "disk_used" and (d["kind"] != "RDS" or not d.get("allocated_storage")):
        return False
    if m == "mem_used" and d["kind"] != "EC2" and not _mem_gib(d.get("spec")):
        return False
    src = METRICS[m]["ec2" if d["kind"] == "EC2" else "rds"]
    return bool(src)


def plan_queries(rules: list[dict], dbs: list[dict]) -> list[tuple[dict, str]]:
    """(DB, 지표) 쌍 — 같은 DB · 지표를 여러 규칙이 써도 한 번만 조회."""
    seen, out = set(), []
    for d in targets(dbs):
        for r in rules:
            if applies(r, d) and (d["key"], r["metric"]) not in seen:
                seen.add((d["key"], r["metric"]))
                out.append((d, r["metric"]))
    return out


def query_count(pairs) -> int:
    n = 0
    for d, m in pairs:
        n += len(METRICS[m]["ec2" if d["kind"] == "EC2" else "rds"])
    return n


def monthly_cost(n_queries: int, interval_minutes: float) -> float:
    cycles = 30 * 24 * 60 / max(interval_minutes, 1)
    return round(n_queries * cycles * GETMETRICDATA_PRICE_PER_1000 / 1000, 2)


def fetch(acct, region: str, pairs: list[tuple[dict, str]], minutes: int, now: datetime | None = None) -> dict:
    """한 계정 · 리전의 (DB, 지표) 값 → {(db_key, metric): 값(정규화 전 원시 합)}. 최근 minutes 분 평균."""
    end = (now or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    period = max(60, int(minutes) * 60)
    start = end - timedelta(seconds=period + 600)  # CloudWatch 수집 지연 여유
    cw = acct.client("cloudwatch", region)
    queries, meta = [], {}
    for d, m in pairs:
        ec2 = d["kind"] == "EC2"
        for spec in METRICS[m]["ec2" if ec2 else "rds"]:
            name, stat = spec[0], spec[1]
            ns = spec[2] if len(spec) > 2 else ("AWS/EC2" if ec2 else ("AWS/DocDB" if d["kind"] == "DocDB" else "AWS/RDS"))
            dims = [{"Name": "InstanceId" if ec2 else "DBInstanceIdentifier", "Value": d["id"]}]
            qid = f"q{len(queries)}"
            queries.append({"Id": qid, "ReturnData": True, "MetricStat": {
                "Metric": {"Namespace": ns, "MetricName": name, "Dimensions": dims}, "Period": period, "Stat": stat}})
            meta[qid] = (d["key"], m, stat == "Sum", period)
    out: dict = {}
    for i in range(0, len(queries), 500):
        kw = {"MetricDataQueries": queries[i:i + 500], "StartTime": start, "EndTime": end, "ScanBy": "TimestampDescending"}
        while True:
            resp = cw.get_metric_data(**kw)
            for r in resp["MetricDataResults"]:
                if not r.get("Values"):
                    continue
                key, m, per_sec, per = meta[r["Id"]]
                v = r["Values"][0] / per if per_sec else r["Values"][0]   # 가장 최근 기간
                out[(key, m)] = out.get((key, m), 0) + v
            if not resp.get("NextToken"):
                break
            kw["NextToken"] = resp["NextToken"]
    return out


def normalize(metric: str, raw: float, d: dict) -> float | None:
    """원시 값 → 규칙 단위 (%, MB, MB/s …)."""
    if metric == "mem_used":
        if d["kind"] == "EC2":
            return raw
        total = _mem_gib(d.get("spec"))
        return None if not total else max(0.0, 100 - raw / (total * GB) * 100)
    if metric == "mem_free":
        return raw / MB
    if metric == "disk_used":
        alloc = d.get("allocated_storage")
        return None if not alloc else max(0.0, 100 - raw / (float(alloc) * GB) * 100)
    if metric == "net":
        return raw / MB
    return raw


def breached(rule: dict, value: float) -> bool:
    return value >= float(rule["threshold"]) if rule.get("op", ">=") == ">=" else value <= float(rule["threshold"])


def fmt(v: float, unit: str) -> str:
    s = f"{v:.0f}" if abs(v) >= 100 or float(v).is_integer() else f"{v:.1f}"
    return f"{s}{unit}" if unit in ("%",) else f"{s} {unit}"


def evaluate(rules: list[dict], dbs: list[dict], get_acct, now: datetime | None = None) -> tuple[list[dict], list[str]]:
    """규칙 평가 → (알림, 오류). get_acct(account 이름) → 세션."""
    rules = [r for r in rules if r.get("enabled", True) and r.get("metric") in METRICS]
    pairs = plan_queries(rules, dbs)
    by_scope: dict = {}
    for d, m in pairs:
        by_scope.setdefault((d["account"], d["region"]), []).append((d, m))
    values, errors = {}, []
    for (acct_name, region), ps in by_scope.items():
        # 같은 계정 · 리전에서도 평균 기간이 다른 규칙은 따로 조회
        for minutes in sorted({int(r.get("minutes") or 10) for r in rules}):
            metrics_for = {r["metric"] for r in rules if int(r.get("minutes") or 10) == minutes}
            sub = [(d, m) for d, m in ps if m in metrics_for]
            if not sub:
                continue
            try:
                got = fetch(get_acct(acct_name), region, sub, minutes, now)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{acct_name}/{region}: {type(e).__name__}: {e}"[:200])
                continue
            for k, v in got.items():
                values[(k[0], k[1], minutes)] = v
    alerts = []
    for d in targets(dbs):
        for r in rules:
            if not applies(r, d):
                continue
            minutes = int(r.get("minutes") or 10)
            raw = values.get((d["key"], r["metric"], minutes))
            if raw is None:
                continue
            v = normalize(r["metric"], raw, d)
            if v is None or not breached(r, v):
                continue
            spec = METRICS[r["metric"]]
            alerts.append({
                "key": f'met|{r["id"]}|{d["key"]}', "state": "on", "event": "metrics", "severity": r.get("severity", "warn"),
                "account": d["account"],
                "title": f'[지표] {d.get("label") or d["id"]} — {r.get("name") or spec["name"]}',
                "text": f'{d["account"]} · {d["region"]} · {d["kind"]} · 최근 {minutes}분 평균 {spec["name"]} '
                        f'{fmt(v, spec["unit"])} (기준 {r.get("op", ">=")} {fmt(float(r["threshold"]), spec["unit"])})',
                "path": "/db?key=" + _quote(d["key"]), "value": round(v, 2), "db_key": d["key"], "minutes": minutes,
                "policy": f'rule:{r["id"]}', "server": d["key"], "server_label": d.get("label") or d["id"],
            })
    return alerts, errors


def _quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe="")
