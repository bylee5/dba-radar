"""알리바바 DB 로그 (화면을 열 때 실시간 조회) — SLS 없이 DB 제품 API 로 읽는다.

  유형       오류 로그                         슬로 쿼리
  AliRDS     rds DescribeErrorLogs             rds DescribeSlowLogRecords
  PolarDB    -                                 polardb DescribeSlowLogRecords
  AliMongo   mongo DescribeErrorRecords        mongo DescribeSlowLogRecords
반환은 CloudWatch 로그 이벤트와 같은 형태 {ts, time, message} (+ 슬로 쿼리는 secs · rows · db).
시각 인자는 UTC 'YYYY-MM-DDTHH:mmZ' (API 규칙).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .client import AliAccount, parse_time

SUPPORTED = {"AliRDS": ("error", "slow"), "PolarDB": ("slow",), "AliMongo": ("error", "slow")}


def kinds(d: dict) -> tuple:
    return SUPPORTED.get(d.get("kind"), ())


def _t(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _ev(when, message: str, **extra) -> dict:
    t = parse_time(when) or datetime.now(timezone.utc)
    return {"ts": int(t.timestamp() * 1000), "time": t, "message": message, "stream": "", **extra}


def _secs(v, ms=False):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x / 1000 if ms else x


def fetch(acct: AliAccount, d: dict, log_type: str, minutes: int = 60, limit: int = 200,
          start: datetime | None = None, end: datetime | None = None) -> list[dict]:
    """DB 하나의 오류 로그(error) 또는 슬로 쿼리(slow). 최신 순."""
    end = end or datetime.now(timezone.utc)
    start = start or end - timedelta(minutes=minutes)
    region, ident, kind = d["region"], d["id"], d.get("kind")
    window = {"StartTime": _t(start), "EndTime": _t(end)}
    out: list[dict] = []
    if kind == "AliRDS" and log_type == "error":
        for x in acct.pages("rds", region, "DescribeErrorLogs", "Items.ErrorLog", {"DBInstanceId": ident, **window}):
            out.append(_ev(x.get("CreateTime"), str(x.get("ErrorInfo") or "")))
    elif kind == "AliRDS" and log_type == "slow":
        for x in acct.pages("rds", region, "DescribeSlowLogRecords", "Items.SQLSlowRecord", {"DBInstanceId": ident, **window}):
            secs = _secs(x.get("QueryTimeMS"), ms=True) if x.get("QueryTimeMS") is not None else _secs(x.get("QueryTimes"))
            out.append(_ev(x.get("ExecutionStartTime"), str(x.get("SQLText") or ""), secs=secs,
                           rows=x.get("ParseRowCounts"), db=x.get("DBName") or ""))
    elif kind == "PolarDB" and log_type == "slow":
        for x in acct.pages("polardb", region, "DescribeSlowLogRecords", "Items.SQLSlowRecord", {"DBClusterId": ident, **window}):
            out.append(_ev(x.get("ExecutionStartTime"), str(x.get("SQLText") or ""), secs=_secs(x.get("QueryTimes")),
                           rows=x.get("ParseRowCounts"), db=x.get("DBName") or "", node=x.get("DBNodeId") or ""))
    elif kind == "AliMongo" and log_type == "error":
        for x in acct.pages("mongo", region, "DescribeErrorRecords", "Items.LogRecords", {"DBInstanceId": ident, **window}):
            out.append(_ev(x.get("CreateTime"), f'{x.get("Category") or ""} {x.get("Content") or ""}'.strip()))
    elif kind == "AliMongo" and log_type == "slow":
        for x in acct.pages("mongo", region, "DescribeSlowLogRecords", "Items.LogRecords", {"DBInstanceId": ident, **window}):
            out.append(_ev(x.get("ExecutionStartTime"), str(x.get("SQLText") or ""), secs=_secs(x.get("QueryTimes"), ms=True),
                           rows=x.get("DocsExamined"), db=f'{x.get("DBName") or ""}.{x.get("TableName") or ""}'.strip(".")))
    out.sort(key=lambda e: -e["ts"])
    return out[:limit]
