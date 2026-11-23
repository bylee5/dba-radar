"""Lambda 함수 (읽기 전용).

리전별 함수 목록 + 최근 24시간 호출 · 오류 · 스로틀(CloudWatch) + 로그 그룹 보관 기간.
환경변수 **값은 저장하지 않는다**. DB 연결을 찾기 위해 값에서 호스트명/IP 만 뽑아 두고(env_hosts),
키 이름 목록만 화면에 보여준다. (모듈 이름: lambda 는 파이썬 예약어라 lambdas)
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

from .guard import guarded
from .session import AccountSession, paginate


# 지원 종료된 런타임 (AWS Lambda 런타임 지원 정책). 설정 lambda.deprecated_runtimes / ending_runtimes 로 덮어쓸 수 있음
DEPRECATED_RUNTIMES = ["python2.7", "python3.6", "python3.7", "python3.8", "python3.9",
                       "nodejs", "nodejs4.3", "nodejs6.10", "nodejs8.10", "nodejs10.x", "nodejs12.x", "nodejs14.x",
                       "nodejs16.x", "nodejs18.x", "java8", "go1.x", "ruby2.5", "ruby2.7", "dotnetcore1.0",
                       "dotnetcore2.0", "dotnetcore2.1", "dotnetcore3.1", "dotnet5.0", "dotnet6", "dotnet7", "provided"]
# 지원 종료가 가까운 런타임 (업그레이드 계획 필요)
ENDING_RUNTIMES = ["nodejs20.x", "python3.10", "ruby3.2"]

_HOST_RE = re.compile(r"(?:(?<=@)|(?<=//)|(?<=^)|(?<=[=,;\s]))"
                      r"((?:\d{1,3}\.){3}\d{1,3}|[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9-]+)+)"
                      r"(?=$|[:/?,;\s])")


def env_hosts(env: dict) -> list[str]:
    """환경변수 값에서 호스트명·IP 후보만 추출 (값 자체는 버림). 점이 2개 이상인 이름만."""
    out = set()
    for v in (env or {}).values():
        for h in _HOST_RE.findall(str(v)):
            if h.count(".") >= 2:  # IP 또는 a.b.c 형태 이상의 호스트명
                out.add(h.lower().rstrip("."))
    return sorted(out)


def runtime_status(rt: str | None, settings: dict) -> str:
    conf = settings.get("lambda") or {}
    if not rt:
        return "image"  # 컨테이너 이미지
    if rt in (conf.get("deprecated_runtimes") or DEPRECATED_RUNTIMES):
        return "deprecated"
    if rt in (conf.get("ending_runtimes") or ENDING_RUNTIMES):
        return "ending"
    return "ok"


def _lambda_metrics(acct: AccountSession, region: str, names: list[str]) -> dict:
    cw = acct.client("cloudwatch", region)
    now = datetime.now(timezone.utc)
    specs = [("Invocations", "Sum"), ("Errors", "Sum"), ("Throttles", "Sum"), ("Duration", "Maximum")]
    queries = [(n, m, s) for n in names for m, s in specs]
    out: dict = {}
    for i in range(0, len(queries), 500):
        batch = queries[i:i + 500]
        qs = [{"Id": f"q{j}", "MetricStat": {"Metric": {"Namespace": "AWS/Lambda", "MetricName": m,
                                                        "Dimensions": [{"Name": "FunctionName", "Value": n}]},
                                             "Period": 86400, "Stat": s}} for j, (n, m, s) in enumerate(batch)]
        for r in cw.get_metric_data(MetricDataQueries=qs, StartTime=now - timedelta(hours=24), EndTime=now,
                                    ScanBy="TimestampDescending")["MetricDataResults"]:
            n, m, s = batch[int(r["Id"][1:])]
            vals = r.get("Values") or []
            v = (sum(vals) if s == "Sum" else max(vals)) if vals else 0
            out.setdefault(n, {})[m] = v
    return out


# Lambda 지표(GetMetricData 는 지표 수만큼 과금)는 함수 목록보다 긴 주기로만 다시 조회
LAMBDA_METRICS_DEFAULT = 6 * 3600
_LMET: dict = {}  # (계정, 리전) → (조회 시각 epoch, 함수 이름 집합, 지표)


def lambda_metrics_period(settings: dict) -> int:
    return int((settings.get("lambda") or {}).get("metrics_refresh_seconds", LAMBDA_METRICS_DEFAULT))


def clear_metric_cache():
    """[새로고침] 시 지표도 즉시 다시 조회."""
    _LMET.clear()


def _cached_lambda_metrics(acct: AccountSession, region: str, names: list[str], settings: dict):
    key = (acct.name, region)
    ent = _LMET.get(key)
    if ent and time.time() - ent[0] < lambda_metrics_period(settings) and set(names) <= ent[1]:
        return ent[2], ent[0]
    mets = _lambda_metrics(acct, region, names)
    _LMET[key] = (time.time(), set(names), mets)
    return mets, _LMET[key][0]


def collect_lambda(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    lam = acct.client("lambda", region)
    fns = guarded(acct, "lambda:ListFunctions", lambda: paginate(lam, "list_functions", "Functions"))
    if not fns:
        return []
    groups = {}
    try:
        groups = {g["logGroupName"]: g for g in paginate(acct.client("logs", region), "describe_log_groups", "logGroups",
                                                         logGroupNamePrefix="/aws/lambda/")}
    except Exception:  # noqa: BLE001
        pass
    try:
        mets, mets_at = _cached_lambda_metrics(acct, region, [f["FunctionName"] for f in fns], settings)
        mets_at = datetime.fromtimestamp(mets_at, timezone.utc)
    except Exception:  # noqa: BLE001
        mets, mets_at = None, None
    rows = []
    for f in fns:
        name = f["FunctionName"]
        vpc = f.get("VpcConfig") or {}
        env = (f.get("Environment") or {}).get("Variables") or {}
        lg_name = (f.get("LoggingConfig") or {}).get("LogGroup") or f"/aws/lambda/{name}"
        lg = groups.get(lg_name)
        m = (mets or {}).get(name, {}) if mets is not None else None
        rt = f.get("Runtime")
        rows.append({
            "account": acct.name, "region": region, "name": name, "arn": f["FunctionArn"],
            "runtime": rt or ("컨테이너 이미지" if f.get("PackageType") == "Image" else "-"),
            "runtime_status": runtime_status(rt, settings),
            "arch": ",".join(f.get("Architectures") or ["x86_64"]), "memory": f.get("MemorySize"),
            "timeout": f.get("Timeout"), "ephemeral": (f.get("EphemeralStorage") or {}).get("Size"),
            "code_size": f.get("CodeSize"), "handler": f.get("Handler", ""),
            "last_modified": _parse_ts(f.get("LastModified")), "description": f.get("Description", ""),
            "role": (f.get("Role") or "").rsplit("/", 1)[-1],
            "vpc_id": vpc.get("VpcId") or "", "subnets": vpc.get("SubnetIds") or [],
            "security_groups": vpc.get("SecurityGroupIds") or [],
            "layers": [l["Arn"].split(":")[-2] + ":" + l["Arn"].split(":")[-1] for l in f.get("Layers") or []],
            "env_keys": sorted(env), "env_hosts": env_hosts(env),
            "tracing": (f.get("TracingConfig") or {}).get("Mode", ""),
            "dlq": bool((f.get("DeadLetterConfig") or {}).get("TargetArn")),
            "kms": bool(f.get("KMSKeyArn")), "log_group": lg_name,
            "log_retention": (lg or {}).get("retentionInDays") if lg else None, "log_exists": bool(lg),
            "log_bytes": (lg or {}).get("storedBytes", 0),
            "metrics_at": mets_at,
            "invocations": None if m is None else int(m.get("Invocations", 0)),
            "errors": None if m is None else int(m.get("Errors", 0)),
            "throttles": None if m is None else int(m.get("Throttles", 0)),
            "max_duration_ms": None if m is None else m.get("Duration"),
        })
    return rows


def _parse_ts(s):
    if not s:
        return None
    try:
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
