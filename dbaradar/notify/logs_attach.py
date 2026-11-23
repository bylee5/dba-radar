"""지표 알림에 그 시간대의 DB 로그 첨부 (오류 로그 · 슬로 쿼리).

알림을 실제로 보낼 때만 CloudWatch Logs 를 조회한다 (기준점 · 반복 방지로 보내지 않는 알림은 조회하지 않음).
  - 오류 로그 : RDS/Aurora MySQL·MariaDB error, PostgreSQL postgresql(ERROR · FATAL · PANIC), EC2 의 *error* 로그 그룹
  - 슬로 쿼리 : MySQL·MariaDB slowquery(쿼리 시간이 긴 순), PostgreSQL 의 duration 줄, DocumentDB profiler
슬로 쿼리 원문에는 값(개인정보 등)이 들어 있을 수 있어 기본으로 SQL 안의 문자열 · 숫자 값을 가린다 (mask).
접속자 IP · 계정이 들어 있는 줄(# User@Host)은 보내지 않는다.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

ERROR_TYPES = ("error", "postgresql")
SLOW_TYPES = ("slowquery", "profiler")
ERROR_PATTERN = "?ERROR ?FATAL ?PANIC ?Error ?Warning"
PG_SLOW_PATTERN = "duration"
DEFAULTS = {"enabled": True, "lines": 5, "mask": True}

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


def _kind(g: dict) -> str | None:
    t = (g.get("log_type") or g["name"].rsplit("/", 1)[-1]).lower()
    if t in SLOW_TYPES or "slow" in t:
        return "slow"
    if t in ERROR_TYPES or "error" in t:
        return "error"
    return None


def summarize_slow(message: str, mask: bool) -> tuple[float, str]:
    """MySQL 슬로 쿼리 이벤트 · PostgreSQL duration 줄 → (초, 한 줄 요약)."""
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


def _short(message: str) -> str:
    line = re.sub(r"\s+", " ", message.strip().splitlines()[0] if message.strip() else "")
    return line[:240]


def fetch_context(acct, region: str, groups: list[dict], minutes: int, conf: dict, fetch, now: datetime | None = None,
                  tz_hours: float = 9) -> dict:
    """알림 시간대 [now - minutes - 5분, now] 의 오류 · 슬로 쿼리. fetch = aws.fetch_log_events 와 같은 형태.
    시각은 표시 시간대(tz_hours)로 적는다."""
    tz = timezone(timedelta(hours=tz_hours))
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(minutes=int(minutes) + 5)
    s_ms, e_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    lines, mask = int(conf.get("lines") or 5), bool(conf.get("mask", True))
    out = {"errors": [], "slow": [], "errors_total": 0, "slow_total": 0, "failed": [],
           "window": (start.astimezone(tz), end.astimezone(tz))}
    slow_items = []
    for g in groups:
        k = _kind(g)
        if not k:
            continue
        pg = (g.get("log_type") or "") == "postgresql"
        stream = g.get("stream")
        try:
            if k == "error":
                ev = fetch(acct, region, g["name"], stream, 0, ERROR_PATTERN, 200, s_ms, e_ms)
                out["errors_total"] += len(ev)
                out["errors"] += [f'{e["time"].astimezone(tz):%H:%M:%S} {_short(e["message"])}' for e in ev[:lines]]
                if pg:  # PostgreSQL 은 슬로 쿼리(duration)도 같은 로그에
                    sv = fetch(acct, region, g["name"], stream, 0, PG_SLOW_PATTERN, 200, s_ms, e_ms)
                    slow_items += [summarize_slow(e["message"], mask) for e in sv]
            else:
                ev = fetch(acct, region, g["name"], stream, 0, "", 200, s_ms, e_ms)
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
    if ctx["errors_total"]:
        parts.append(f"오류 로그 {ctx['errors_total']}건 ({rng}):")
        parts += ctx["errors"]
    if ctx["slow_total"]:
        parts.append(f"슬로 쿼리 {ctx['slow_total']}건 (쿼리 시간 긴 순):")
        parts += ctx["slow"]
    if not parts:
        parts.append(f"이 시간대({rng}) 오류 로그 · 슬로 쿼리 없음")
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
            ctx = fetch_context(get_acct(d["account"]), d["region"], groups, a.get("minutes") or 10, conf, fetch, now, tz_hours)
            a["detail"] = format_detail(ctx)
        except Exception as e:  # noqa: BLE001
            a["detail"] = f"로그 조회 실패: {type(e).__name__}"
