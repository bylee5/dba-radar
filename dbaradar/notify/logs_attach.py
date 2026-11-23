"""지표 알림에 그 시간대의 DB 로그 첨부 (오류 로그 · 슬로 쿼리).

알림을 실제로 보낼 때만 CloudWatch Logs 를 조회한다 (기준점 · 반복 방지로 보내지 않는 알림은 조회하지 않음).
엔진마다 로그 종류 · 형식이 달라 LOG_PROFILES 표로 읽는다 (CloudWatch 로그 그룹 이름의 마지막 부분 = 로그 종류).

  엔진                    로그 종류      오류로 보는 줄                         슬로 쿼리
  MySQL · MariaDB ·       error          [ERROR] · [Warning] ([Note] 제외)      slowquery (Query_time 긴 순)
    Aurora MySQL
  PostgreSQL ·            postgresql     ERROR · FATAL · PANIC                   같은 로그의 duration 줄
    Aurora PostgreSQL                                                            (log_min_duration_statement 설정 필요)
  Oracle                  alert          ORA- · TNS- · Errors in file            (내보내지 않음)
  SQL Server              error          Error: · Severity:                      (내보내지 않음)
  DocumentDB              profiler       -                                       profiler (JSON, millis 긴 순)
  Neptune                 slowquery      -                                       slowquery (JSON)
  EC2 설치형              이름에 error / slow 가 들어간 로그 그룹
  읽지 않는 로그: general · audit · listener · agent · rds-events · trace · upgrade (양이 많거나 오류 로그가 아님)

슬로 쿼리 원문에는 값(개인정보 등)이 들어 있을 수 있어 기본으로 SQL · 필터 안의 문자열 · 숫자 값을 가린다 (mask).
접속자 IP · 계정이 들어 있는 줄(# User@Host)은 보내지 않는다.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

MYSQL_ERR = "?ERROR ?Warning"                          # [Note] 는 제외
PG_ERR = "?ERROR ?FATAL ?PANIC"
ORACLE_ERR = '?"ORA-" ?"TNS-" ?Errors'
MSSQL_ERR = "?Error ?Severity"
ERROR_PATTERN = "?ERROR ?FATAL ?PANIC ?Error ?Warning"   # 종류를 모를 때 (EC2 등)
PG_SLOW_PATTERN = "duration"
# 로그 종류 → (구분, 오류 필터, 같은 로그에서 슬로 쿼리 필터)
LOG_PROFILES = {
    "error": ("error", None, None),            # MySQL · MariaDB · Aurora MySQL · SQL Server (엔진으로 필터 결정)
    "postgresql": ("error", PG_ERR, PG_SLOW_PATTERN),
    "alert": ("error", ORACLE_ERR, None),      # Oracle alert log
    "slowquery": ("slow", None, None),         # MySQL · Aurora MySQL · Neptune
    "profiler": ("slow", None, None),          # DocumentDB
}
SKIP_TYPES = {"general", "audit", "listener", "agent", "rds-events", "trace", "upgrade", "oemagent", "iam-db-auth-error"}
NO_SLOW_LOG = ("oracle", "sqlserver")          # CloudWatch 로 슬로 쿼리 로그를 내보내지 않는 엔진
DEFAULTS = {"enabled": True, "lines": 5, "mask": True}
FETCH_LIMIT = 200   # 로그 종류마다 읽는 최대 이벤트 수

_Q_TIME = re.compile(r"Query_time:\s*([\d.]+)")
_ROWS = re.compile(r"Rows_examined:\s*(\d+)")
_PG_DUR = re.compile(r"duration:\s*([\d.]+)\s*ms", re.I)
_STR = re.compile(r"'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\"")
_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")


def conf_of(notify_conf: dict) -> dict:
    return {**DEFAULTS, **(notify_conf.get("metric_logs") or {})}


def mask_sql(sql: str) -> str:
    """SQL 의 문자열 · 숫자 값을 ? / N 으로 (구조만 남김)."""
    return _NUM.sub("N", _STR.sub("'?'", sql))


def groups_for(d: dict, snap: dict) -> list[dict]:
    """DB 에 연결된 로그 그룹. Aurora · DocDB 멤버는 클러스터 로그 그룹에서 '자기 인스턴스 스트림' 만 (stream 지정)."""
    out = list(d.get("log_groups") or [])
    if d.get("cluster_id"):
        for x in snap.get("dbs") or []:
            if x.get("role") == "cluster" and x["id"] == d["cluster_id"] and x["account"] == d["account"] \
                    and x["region"] == d["region"]:
                # 클러스터 로그 그룹에는 멤버 인스턴스마다 인스턴스 이름의 로그 스트림이 있음
                out += [{**g, "stream": d["id"]} for g in x.get("log_groups") or []]
    seen, uniq = set(), []
    for g in out:
        if g["name"] not in seen:
            seen.add(g["name"])
            uniq.append(g)
    return uniq


def _type(g: dict) -> str:
    return (g.get("log_type") or g["name"].rsplit("/", 1)[-1]).lower()


def _kind(g: dict) -> str | None:
    t = _type(g)
    if t in SKIP_TYPES:
        return None
    if t in LOG_PROFILES:
        return LOG_PROFILES[t][0]
    if "slow" in t:                # EC2 설치형: /ec2/db/<서버>/mysql-slow 등
        return "slow"
    if "error" in t or t.endswith(".err"):
        return "error"
    return None


def error_pattern(g: dict, engine: str) -> str:
    """로그 종류 · 엔진에 맞는 오류 필터."""
    t, e = _type(g), (engine or "").lower()
    prof = LOG_PROFILES.get(t)
    if prof and prof[1]:
        return prof[1]
    if t == "error":
        return MSSQL_ERR if "sqlserver" in e else MYSQL_ERR
    return ERROR_PATTERN


def _mask_json(v):
    """DocDB 필터 등 JSON 안의 값을 가림 (키 · 연산자는 유지)."""
    if isinstance(v, dict):
        return {k: _mask_json(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_mask_json(x) for x in v][:5]
    if isinstance(v, bool) or v is None:
        return v
    return "?" if isinstance(v, str) else "N"


def summarize_json_slow(message: str, mask: bool) -> tuple[float, str] | None:
    """DocumentDB profiler · Neptune slowquery (JSON) → (초, 요약). JSON 이 아니면 None."""
    try:
        d = json.loads(message)
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    ms = d.get("millis") or d.get("queryTimeMillis") or d.get("queryTime") or 0
    try:
        secs = float(ms) / 1000
    except (TypeError, ValueError):
        secs = 0.0
    if "op" in d or "ns" in d:            # DocumentDB profiler
        cmd = d.get("command") or {}
        filt = cmd.get("filter") or cmd.get("q") or cmd.get("pipeline") or {}
        body = json.dumps(_mask_json(filt) if mask else filt, ensure_ascii=False)
        extra = f' · docs {int(d["docsExamined"]):,}' if str(d.get("docsExamined", "")).isdigit() else ""
        return secs, f'{secs:.1f}s{extra} · {d.get("op", "")} {d.get("ns", "")} {body}'[:260]
    q = d.get("queryString") or d.get("query") or ""          # Neptune
    q = re.sub(r"\s+", " ", str(q))
    return secs, f"{secs:.1f}s · {(mask_sql(q) if mask else q)[:220]}"


def log_links(d: dict, snap: dict) -> dict:
    """화면용: DB 의 로그 그룹 링크와 '오류' 로그(엔진별 필터). Aurora · DocDB 멤버는 자기 인스턴스 스트림.
    반환 {"groups": [{type, group, stream, kind}], "errors": [{group, stream, pattern}]}"""
    groups = groups_for(d, snap)
    out = {"groups": [], "errors": []}
    order = {"error": 0, "slow": 1, None: 2}
    for g in sorted(groups, key=lambda g: (order.get(_kind(g), 2), _type(g))):
        k = _kind(g)
        out["groups"].append({"type": _type(g), "group": g["name"], "stream": g.get("stream"), "kind": k})
        if k == "error":
            out["errors"].append({"group": g["name"], "stream": g.get("stream"), "pattern": error_pattern(g, d.get("engine") or "")})
    return out


def summarize_slow(message: str, mask: bool) -> tuple[float, str]:
    """MySQL 슬로 쿼리 이벤트 · PostgreSQL duration 줄 · JSON(DocDB · Neptune) → (초, 한 줄 요약)."""
    if message.lstrip().startswith("{"):
        j = summarize_json_slow(message, mask)
        if j:
            return j
    m = _Q_TIME.search(message)
    if m:
        secs = float(m.group(1))
        rows = _ROWS.search(message)
        stmt = " ".join(l.strip() for l in message.splitlines()
                        if l.strip() and not l.startswith("#") and not l.upper().startswith(("SET TIMESTAMP", "USE ")))
    else:
        pm = _PG_DUR.search(message)
        secs = float(pm.group(1)) / 1000 if pm else 0.0
        stmt = re.sub(r"^.*?(statement|execute [^:]*):\s*", "", message.strip().splitlines()[0] if message.strip() else "")
        rows = None
    stmt = re.sub(r"\s+", " ", stmt).strip()
    if mask:
        stmt = mask_sql(stmt)
    head = f"{secs:.1f}s" + (f" · rows {int(rows.group(1)):,}" if rows else "")
    return secs, f"{head} · {stmt[:220]}"


_TS_ONLY = re.compile(r"^\s*\d{4}-\d{2}-\d{2}[T ][\d:.]+(Z|[+-]\d{2}:?\d{2})?\s*$")


def _short(message: str) -> str:
    """오류 이벤트 → 한 줄. Oracle alert 처럼 첫 줄이 시각뿐이면 그 다음 줄들을 이어 붙임."""
    lines = [l.strip() for l in message.strip().splitlines() if l.strip()]
    if lines and _TS_ONLY.match(lines[0]):
        lines = lines[1:]
    return re.sub(r"\s+", " ", " | ".join(lines[:3]))[:240]


def fetch_context(acct, region: str, groups: list[dict], minutes: int, conf: dict, fetch, now: datetime | None = None,
                  tz_hours: float = 9, engine: str = "") -> dict:
    """알림 시간대 [now - minutes - 5분, now] 의 오류 · 슬로 쿼리. fetch = aws.fetch_log_events 와 같은 형태.
    시각은 표시 시간대(tz_hours)로 적는다."""
    tz = timezone(timedelta(hours=tz_hours))
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(minutes=int(minutes) + 5)
    s_ms, e_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    lines, mask = int(conf.get("lines") or 5), bool(conf.get("mask", True))
    out = {"errors": [], "slow": [], "errors_total": 0, "slow_total": 0, "failed": [],
           "window": (start.astimezone(tz), end.astimezone(tz)), "engine": engine,
           "has_error_log": False, "has_slow_log": False}
    slow_items = []
    for g in groups:
        k = _kind(g)
        if not k:
            continue
        prof = LOG_PROFILES.get(_type(g)) or (k, None, None)
        stream = g.get("stream")
        out["has_error_log"] |= k == "error"
        out["has_slow_log"] |= k == "slow" or bool(prof[2])
        try:
            if k == "error":
                ev = fetch(acct, region, g["name"], stream, 0, error_pattern(g, engine), FETCH_LIMIT, s_ms, e_ms)
                out["errors_total"] += len(ev)
                out["errors"] += [f'{e["time"].astimezone(tz):%H:%M:%S} {_short(e["message"])}' for e in ev[:lines]]
                if prof[2]:  # PostgreSQL 은 슬로 쿼리(duration)도 같은 로그에
                    sv = fetch(acct, region, g["name"], stream, 0, prof[2], FETCH_LIMIT, s_ms, e_ms)
                    slow_items += [summarize_slow(e["message"], mask) for e in sv]
            else:
                ev = fetch(acct, region, g["name"], stream, 0, "", FETCH_LIMIT, s_ms, e_ms)
                slow_items += [summarize_slow(e["message"], mask) for e in ev]
        except Exception as e:  # noqa: BLE001 - 로그를 못 읽어도 알림은 보냄
            out["failed"].append(f'{g["name"]}: {type(e).__name__}')
    slow_items.sort(key=lambda x: -x[0])
    out["slow_total"] = len(slow_items)
    out["slow"] = [s for _, s in slow_items[:lines]]
    out["errors"] = out["errors"][:lines]
    return out


def format_detail(ctx: dict) -> str:
    start, end = ctx["window"]
    rng = f"{start:%H:%M}~{end:%H:%M}"
    parts = []
    cap = lambda n: f"{n}건 이상" if n >= FETCH_LIMIT else f"{n}건"  # noqa: E731
    if ctx["errors_total"]:
        parts.append(f"오류 로그 {cap(ctx['errors_total'])} ({rng}):")
        parts += ctx["errors"]
    if ctx["slow_total"]:
        parts.append(f"슬로 쿼리 {cap(ctx['slow_total'])} (쿼리 시간 긴 순):")
        parts += ctx["slow"]
    if not parts:
        parts.append(f"이 시간대({rng}) 오류 로그 · 슬로 쿼리 없음")
    eng = (ctx.get("engine") or "").lower()
    if not ctx.get("has_slow_log"):
        if any(x in eng for x in NO_SLOW_LOG):
            parts.append("(이 엔진은 슬로 쿼리 로그를 CloudWatch 로 내보내지 않음)")
        elif ctx.get("has_error_log"):
            parts.append("(슬로 쿼리 로그 내보내기 꺼짐)")
    elif not ctx["slow_total"] and "postgres" in eng:
        parts.append("(PostgreSQL 슬로 쿼리는 log_min_duration_statement 설정이 있어야 기록됨)")
    if ctx["failed"]:
        parts.append("로그 조회 실패: " + ", ".join(ctx["failed"])[:200])
    return "\n".join(parts)


def attach(alerts: list[dict], snap: dict, get_acct, conf: dict, fetch, now: datetime | None = None,
           max_alerts: int = 20, tz_hours: float = 9) -> None:
    """보낼 지표 알림에 detail(로그) 을 채운다. 로그 그룹이 없는 DB 는 안내만."""
    by_key = snap.get("db_by_key") or {d["key"]: d for d in snap.get("dbs") or []}
    for a in alerts[:max_alerts]:
        d = by_key.get(a.get("db_key"))
        if not d:
            continue
        groups = [g for g in groups_for(d, snap) if _kind(g)]
        if not groups:
            a["detail"] = "연결된 오류 로그 · 슬로 쿼리 로그 그룹 없음 (CloudWatch Logs 내보내기 확인)"
            continue
        try:
            ctx = fetch_context(get_acct(d["account"]), d["region"], groups, a.get("minutes") or 10, conf, fetch, now, tz_hours,
                                d.get("engine") or "")
            a["detail"] = format_detail(ctx)
        except Exception as e:  # noqa: BLE001
            a["detail"] = f"로그 조회 실패: {type(e).__name__}"
