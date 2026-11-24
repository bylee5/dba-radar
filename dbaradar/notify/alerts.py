"""스냅샷 · 변경 이력 → 알림 항목 (데이터 수집 항목별).

알림 항목 = {"key": 중복 판정 키, "state": 상태(바뀌면 다시 알림, "once" 는 한 번만), "severity": bad|warn|info,
             "account", "title", "text", "detail"?, "path": 화면 링크(사이트 주소 뒤), "server": 서버별 음소거 키,
             "server_label", "db_kind"?: 대상 유형 필터용, "from_history"?: 변경 이력에서 온 항목}

데이터 수집 항목(topic) — 사용자가 알림을 만들 때 고른다 (catalog.DATA_TOPICS)
  replication      DMS · DTS 복제 작업 오류 · 중지 · 테이블 오류 · 지연 (오류 내용 포함)
  domain           내부 도메인 레코드 추가 · 삭제 · 값 변경 (Route 53 · PrivateZone, 변경 이력)
  inventory        DB 인벤토리에 서버 추가 · 삭제 (변경 이력)
  db_config        DB 의 중요한 설정 변경 (변경 이력)
  events           이벤트 (AWS RDS · DMS · EC2 예약 · 알리바바 RDS) — 최근 24시간 안에 생긴 것만, 한 번씩
  recommendations  권장사항 (AWS RDS 권장사항 · 자체 점검)
  collect_errors   계정 · 데이터셋 조회 실패 (권한 · 자격증명)
  s3               S3 · OSS 버킷 — 공개 · 공개 차단 꺼짐 · 암호화 없음 · 버전 관리 꺼짐
  lambda           Lambda · FC 함수 — 최근 24시간 오류 · 스로틀, 지원 종료(예정) 런타임
  lb               로드밸런서 — 비정상 대상, 인터넷 공개 로드밸런서가 DB 로 연결
  db_logs          DB 오류 로그 — 엔진별 오류 필터, 최근 N분 안에 오류가 있으면 (오류가 멈추면 해소)
지표 임계값(CloudWatch) 은 metrics.py.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from ..checks import run_checks
from ..terms import status_level

SEVERITY_RANK = {"info": 0, "warn": 1, "bad": 2}
HISTORY_TOPICS = ("domain", "inventory", "db_config")   # 변경 이력에서 읽는 항목 (각 행은 한 번만)
EVENT_HOURS = 24                                         # 이벤트: 이 시간 안에 생긴 것만 (dedup 의 ONCE_TTL 보다 짧게)

# 변경 이력 항목 → 심각도. 여기에 없는 항목은 info
CHANGE_FIELD_SEVERITY = {
    "public": "bad", "encrypted": "bad", "security_groups": "warn", "deletion_protection": "warn",
    "backup_retention": "warn", "status": "warn", "multi_az": "warn", "class": "info", "engine_version": "info",
    "log_exports": "info", "parameter_group": "info", "endpoint": "warn", "port": "warn",
}
# 알림으로 보내지 않는 변경 항목 (자주 바뀌고 운영 판단에 덜 중요)
CHANGE_FIELD_SKIP = {"tags", "elb", "domains", "storage", "members", "ca_cert", "maintenance_window",
                     "storage_throughput", "monitoring_interval", "pi_retention"}
CHECK_SEVERITY = {"high": "bad", "medium": "warn", "low": "info", "informational": "info"}
DB_RTYPES = {"RDS", "Aurora", "DocDB", "Neptune", "EC2", "VM", "AliRDS", "PolarDB", "AliMongo", "ECS"}
EVENT_CATEGORIES = {   # 이벤트 범주 → (화면 이름, 심각도)
    "failure": ("장애 · 오류", "bad"), "failover": ("장애 조치 (failover)", "warn"), "low storage": ("스토리지 부족", "warn"),
    "maintenance": ("유지관리", "info"), "notification": ("알림", "info"), "availability": ("가용성", "warn"),
    "configuration change": ("구성 변경", "info"), "backup": ("백업", "info"), "recovery": ("복구", "info"),
    "scheduled": ("예약 이벤트 (EC2)", "warn"), "security": ("보안", "warn"),
}


def db_path(key: str) -> str:
    return "/db?key=" + quote(key, safe="")


# ---------------------------------------------------------------- 변경 이력 (도메인 · 인벤토리 · 설정)
def _change_item(c: dict) -> dict:
    is_db = c["rtype"] in DB_RTYPES
    if c["change"] == "created":
        sev, what = "info", "신규"
    elif c["change"] == "deleted":
        sev, what = ("bad" if is_db else "warn"), "삭제"
    else:
        f = c.get("field") or ""
        sev = CHANGE_FIELD_SEVERITY.get(f, "info" if is_db else "warn")
        if f == "public":
            sev = "bad" if str(c.get("new")) in ("예", "True") else "info"
        if f == "encrypted" and str(c.get("new")) not in ("아니오", "False"):
            sev = "info"
        what = f'{c.get("field_label") or f}: {c.get("old") or "-"} → {c.get("new") or "-"}'
    return {
        "key": f'chg|{c["id"]}', "state": "once", "severity": sev, "account": c["account"],
        "title": f'[{c.get("type_label") or c["rtype"]}] {c["name"]} {"변경" if c["change"] == "modified" else what}',
        "text": f'{c["account"]} · {c["region"]}' + (f" · {what}" if c["change"] == "modified" else ""),
        "path": db_path(c["key"]) if is_db and c["change"] != "deleted" else "/changes",
        "server": c["key"], "server_label": c["name"], "db_kind": c["rtype"] if is_db else None,
        "from_history": True, "change_id": c["id"], "change": c["change"],
    }


def change_alerts(rows: list[dict], fields_skip=CHANGE_FIELD_SKIP) -> list[dict]:
    """변경 이력 행(History.changes_after) → 알림 (종류 구분 없이 전부 — 예전 'DB 변경' 과 같은 범위)."""
    return [_change_item(c) for c in rows if not (c["change"] == "modified" and c.get("field") in fields_skip)]


def history_alerts(topic: str, rows: list[dict], options: dict | None = None) -> list[dict]:
    """변경 이력 → 항목별 알림. options.changes: 고른 변경 종류 (created · deleted · modified)."""
    opts = options or {}
    if topic == "domain":
        kinds = set(opts.get("changes") or ("created", "deleted", "modified"))
        rows = [c for c in rows if c["rtype"] == "Route53" and c["change"] in kinds]
    elif topic == "inventory":
        kinds = set(opts.get("changes") or ("created", "deleted"))
        rows = [c for c in rows if c["rtype"] in DB_RTYPES and c["change"] in kinds and c["change"] != "modified"]
    elif topic == "db_config":
        rows = [c for c in rows if c["rtype"] in DB_RTYPES and c["change"] == "modified"
                and c.get("field") not in CHANGE_FIELD_SKIP]
    else:
        return []
    return [_change_item(c) for c in rows]


# ---------------------------------------------------------------- 데이터 복제
def replication_alerts(snap: dict, delay_warn_ms: int = 60_000, options: dict | None = None) -> list[dict]:
    srcs = set((options or {}).get("sources") or ("dms", "dts"))
    out = []
    for t in (snap.get("dms") or []) if "dms" in srcs else []:
        if t.get("kind") not in ("task", "serverless"):
            continue
        lv = status_level(t.get("status"))
        errored = int(t.get("tables_errored") or 0)
        if lv != "bad" and not errored:
            continue
        failure = (t.get("last_failure") or "").strip()
        stop = (t.get("stop_reason") or "").strip()
        state = f'{t.get("status")}|tbl_err={errored}'
        detail = "\n".join(x for x in (f"마지막 오류: {failure}" if failure else "", f"중지 사유: {stop}" if stop else "") if x)
        out.append({
            "key": f'dms|{t["account"]}|{t["region"]}|{t["id"]}', "state": state,
            "severity": "bad", "account": t["account"],
            "title": f'[DMS] 복제 작업 {t["id"]} {t.get("status") or ""}'.strip() + (f" · 테이블 오류 {errored}" if errored else ""),
            "text": f'{t["account"]} · {t["region"]}' + (f' · {t.get("migration_type")}' if t.get("migration_type") else ""),
            "detail": detail[:1500], "path": "/replication?src=dms",
            "server": f'dms:{t["account"]}:{t["region"]}:{t["id"]}', "server_label": f'DMS {t["id"]}',
        })
    for j in (snap.get("dts") or []) if "dts" in srcs else []:
        st = j.get("status_norm") or ""
        delay = j.get("delay_ms") or 0
        slow = st == "running" and delay and delay > delay_warn_ms
        if st not in ("failed", "stopped") and not slow:
            continue
        name = j.get("name") or j.get("id")
        if slow:
            sev, state, head = "warn", "delay", f"지연 {int(delay) // 1000}초"
        else:
            sev, state, head = ("bad" if st == "failed" else "warn"), st, j.get("status") or st
        out.append({
            "key": f'dts|{j["account"]}|{j["region"]}|{j["id"]}', "state": state,
            "severity": sev, "account": j["account"], "title": f"[DTS] 복제 작업 {name} {head}",
            "text": f'{j["account"]} · {j["region"]}' + (f' · {j.get("job_type")}' if j.get("job_type") else ""),
            "detail": (f'오류: {j["error"]}' if j.get("error") else "")[:1500], "path": "/replication?src=dts",
            "server": f'dts:{j["account"]}:{j["region"]}:{j["id"]}', "server_label": f"DTS {name}",
        })
    return out


# ---------------------------------------------------------------- 이벤트
def _as_dt(v):
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, str) and v:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def event_alerts(snap: dict, options: dict | None = None, now: datetime | None = None) -> list[dict]:
    """최근 EVENT_HOURS 시간 안의 이벤트 → 한 번씩. options.categories: 고른 범주 (비우면 전부)."""
    cats = set((options or {}).get("categories") or [])
    since = (now or datetime.now(timezone.utc)) - timedelta(hours=EVENT_HOURS)
    out = []
    for e in snap.get("events") or []:
        if e.get("rtype", "event") != "event":
            continue
        at = _as_dt(e.get("date"))
        if at is None or at < since:
            continue
        ecats = [str(c).lower() for c in e.get("categories") or []] or ["notification"]
        if cats and not cats & set(ecats):
            continue
        sev = max((EVENT_CATEGORIES.get(c, ("", "info"))[1] for c in ecats), key=lambda s: SEVERITY_RANK[s])
        msg = (e.get("message") or "").strip()
        digest = hashlib.sha1(f'{msg}|{at.isoformat()}'.encode("utf-8")).hexdigest()[:12]
        src = e.get("db_label") or e.get("source_id") or "-"
        out.append({
            "key": f'evt|{e["account"]}|{e["region"]}|{e.get("service", "")}|{e.get("source_id", "")}|{digest}',
            "state": "once", "severity": sev, "account": e["account"],
            "title": f'[이벤트 · {e.get("service", "")}] {src} — {", ".join(EVENT_CATEGORIES.get(c, (c,))[0] for c in ecats)}',
            "text": f'{e["account"]} · {e["region"]} · {msg[:300]}', "path": db_path(e["db_key"]) if e.get("db_key") else "/events",
            "server": e.get("db_key") or f'evt:{e["account"]}:{e.get("source_id", "")}', "server_label": src,
            "db_kind": e.get("kind") if e.get("kind") in DB_RTYPES else None,
        })
    return out


# ---------------------------------------------------------------- 권장사항
def check_alerts(snap: dict, settings: dict) -> list[dict]:
    out = []
    for c in run_checks(snap, settings):
        sev = CHECK_SEVERITY.get(c["severity"], "info")
        out.append({
            "key": f'chk|{c["db_key"]}|{c["check"]}', "state": "on", "severity": sev,
            "account": c["account"], "title": f'[점검] {c["db_label"]} — {c["check"]}',
            "text": f'{c["account"]} · {c["region"]} · {c["detail"]}'[:300], "path": db_path(c["db_key"]),
            "server": c["db_key"], "server_label": c["db_label"], "db_kind": c.get("kind"),
        })
    return out


def aws_rec_alerts(snap: dict) -> list[dict]:
    """AWS RDS 권장사항 중 진행 중(active)인 것."""
    out = []
    by_key = snap.get("db_by_key") or {}
    for r in snap.get("recs") or []:
        if str(r.get("status") or "").lower() != "active":
            continue
        d = by_key.get(r.get("db_key")) if r.get("db_key") else None
        label = (d or {}).get("label") or r.get("resource") or "-"
        out.append({
            "key": f'rec|{r["account"]}|{r["region"]}|{r.get("id")}', "state": "active",
            "severity": CHECK_SEVERITY.get(str(r.get("severity") or "").lower(), "info"), "account": r["account"],
            "title": f'[권장사항] {label} — {r.get("type") or r.get("category") or ""}'.rstrip(" —"),
            "text": f'{r["account"]} · {r["region"]} · {(r.get("detection") or r.get("description") or "")[:250]}',
            "detail": (f'권장 조치: {r["recommendation"]}' if r.get("recommendation") else "")[:800],
            "path": db_path(r["db_key"]) if r.get("db_key") else "/recommendations",
            "server": r.get("db_key") or f'rec:{r["account"]}:{r.get("resource", "")}', "server_label": label,
            "db_kind": (d or {}).get("kind"),
        })
    return out


def recommendation_alerts(snap: dict, settings: dict, options: dict | None = None) -> list[dict]:
    srcs = set((options or {}).get("sources") or ("aws", "checks"))
    return (aws_rec_alerts(snap) if "aws" in srcs else []) + (check_alerts(snap, settings) if "checks" in srcs else [])


# ---------------------------------------------------------------- S3 · OSS 버킷
S3_CHECKS = {   # 점검 → (화면 이름, 심각도)
    "public": ("공개 버킷", "bad"), "open": ("공개 차단 꺼짐", "warn"),
    "no_encryption": ("기본 암호화 없음", "warn"), "no_versioning": ("버전 관리 꺼짐", "info"),
}


def s3_alerts(snap: dict, options: dict | None = None) -> list[dict]:
    """버킷 설정 점검 — options.checks: 고른 점검 (기본: 공개 · 암호화 없음)."""
    checks = set((options or {}).get("checks") or ("public", "no_encryption"))
    out = []
    for b in snap.get("s3") or []:
        found = []
        if b.get("public") == "public":
            found.append("public")
        elif b.get("public") == "open":
            found.append("open")
        if b.get("encryption") == "없음":
            found.append("no_encryption")
        if b.get("versioning") in ("Disabled", "Suspended"):
            found.append("no_versioning")
        svc = "OSS" if b.get("cloud") == "ali" else "S3"
        for c in found:
            if c not in checks:
                continue
            name, sev = S3_CHECKS[c]
            out.append({
                "key": f's3|{b["account"]}|{b["name"]}|{c}', "state": "on", "severity": sev, "account": b["account"],
                "title": f'[{svc}] {b["name"]} — {name}', "text": f'{b["account"]} · {b.get("region") or "-"}',
                "path": "/s3", "server": f's3:{b["account"]}:{b["name"]}', "server_label": f'{svc} {b["name"]}',
            })
    return out


# ---------------------------------------------------------------- Lambda · Function Compute
LAMBDA_CHECKS = {"errors": ("오류", "warn"), "throttles": ("스로틀", "warn"),
                 "deprecated": ("지원 종료 런타임", "warn"), "ending": ("지원 종료 예정 런타임", "info")}


def lambda_alerts(snap: dict, options: dict | None = None) -> list[dict]:
    """함수 점검 — 최근 24시간 오류 · 스로틀(CloudWatch 지표를 수집할 때), 런타임 지원 종료.
    options.checks: 고른 점검, options.scope: ["db"] 이면 DB 와 연결된 함수만."""
    opts = options or {}
    checks = set(opts.get("checks") or ("errors", "deprecated"))
    db_only = "db" in (opts.get("scope") or [])
    out = []
    for f in snap.get("lambdas") or []:
        if db_only and not f.get("db_links"):
            continue
        svc = "FC" if f.get("cloud") == "ali" else "Lambda"
        base = {"account": f["account"], "path": "/lambda", "server": f'fn:{f["account"]}:{f["region"]}:{f["name"]}',
                "server_label": f'{svc} {f["name"]}'}
        dbs = ", ".join(x["db_label"] for x in (f.get("db_links") or [])[:3])
        where = f'{f["account"]} · {f["region"]}' + (f" · DB {dbs}" if dbs else "")

        def add(check, state, text):
            name, sev = LAMBDA_CHECKS[check]
            out.append({**base, "key": f'fn|{f["account"]}|{f["region"]}|{f["name"]}|{check}', "state": state,
                        "severity": sev, "title": f'[{svc}] {f["name"]} — {name}', "text": text})
        if "errors" in checks and (f.get("errors") or 0) > 0:
            add("errors", "on", f'{where} · 최근 24시간 오류 {f["errors"]:,}회 / 호출 {f.get("invocations") or 0:,}회')
        if "throttles" in checks and (f.get("throttles") or 0) > 0:
            add("throttles", "on", f'{where} · 최근 24시간 스로틀 {f["throttles"]:,}회')
        rs = f.get("runtime_status")
        if rs in ("deprecated", "ending") and rs in checks:
            add(rs, "on", f'{where} · 런타임 {f.get("runtime")}')
    return out


# ---------------------------------------------------------------- 로드밸런서
BAD_HEALTH = {"unhealthy", "outofservice", "unavailable"}


def lb_alerts(snap: dict, options: dict | None = None) -> list[dict]:
    """로드밸런서 점검 — options.checks: unhealthy(비정상 대상) · public_db(인터넷 공개 LB 가 DB 로 연결),
    options.scope: ["db"] 이면 DB 로 연결된 대상 그룹만 (비정상 대상 점검)."""
    opts = options or {}
    checks = set(opts.get("checks") or ("unhealthy", "public_db"))
    db_only = "db" in (opts.get("scope") or [])
    out = []
    for x in snap.get("elbs") or []:
        dbt = {t["id"]: t["db_label"] for t in x.get("db_targets") or []}
        svc = "알리바바 LB" if x.get("cloud") == "ali" else "로드밸런서"
        label = x["lb_name"] + (f' / {x["tg_name"]}' if x.get("tg_name") else "")
        base = {"account": x["account"], "path": "/elb", "server": f'lb:{x["account"]}:{x["region"]}:{x["lb_name"]}',
                "server_label": f'{svc} {x["lb_name"]}'}
        if "unhealthy" in checks and (dbt or not db_only):
            bad = [t for t in x.get("targets") or [] if str(t.get("health") or "").lower() in BAD_HEALTH]
            if bad:
                total = len(x.get("targets") or [])
                lines = [f'{t["id"]}{" (DB " + dbt[t["id"]] + ")" if t["id"] in dbt else ""}: {t.get("health")}'
                         + (f' — {t["reason"]}' if t.get("reason") else "") for t in bad[:10]]
                out.append({**base, "key": f'lb|{x["account"]}|{x["region"]}|{x["lb_arn"]}|{x.get("tg_arn") or ""}',
                            "state": f"unhealthy={len(bad)}", "severity": "bad" if len(bad) == total else "warn",
                            "title": f'[{svc}] {label} — 비정상 대상 {len(bad)}/{total}',
                            "text": f'{x["account"]} · {x["region"]}' + (f' · DB {", ".join(sorted(set(dbt.values())))}' if dbt else ""),
                            "detail": "\n".join(lines)})
        if "public_db" in checks and dbt and x.get("scheme") == "internet-facing":
            out.append({**base, "key": f'lbpub|{x["account"]}|{x["region"]}|{x["lb_arn"]}|{x.get("tg_arn") or ""}',
                        "state": "on", "severity": "bad", "title": f'[{svc}] {label} — 인터넷 공개 로드밸런서가 DB 로 연결',
                        "text": f'{x["account"]} · {x["region"]} · 리스너 {", ".join(x.get("listeners") or []) or "-"} · '
                                f'DB {", ".join(sorted(set(dbt.values())))}'})
    return out


# ---------------------------------------------------------------- DB 로그 오류
DB_LOG_WINDOWS = (15, 60, 180, 1440)   # 마지막 오류가 이 시간(분) 안에 있으면 알림


def db_log_alerts(snap: dict, summary: dict, options: dict | None = None, now: datetime | None = None) -> list[dict]:
    """DB 오류 로그 (엔진별 오류 필터 — 인벤토리 '오류' 링크와 같은 규칙).
    summary: {DB 키: {count, more, last_ts(ms), last_msg, recent: [{ts, msg}]}} — 최근 24시간 조회 결과.
    options.window: 마지막 오류가 이 시간(분) 안에 있을 때만 (기본 60분) — 오류가 멈추면 '해소'."""
    try:
        window = int((options or {}).get("window") or 60)
    except (TypeError, ValueError):
        window = 60
    since_ms = ((now or datetime.now(timezone.utc)) - timedelta(minutes=window)).timestamp() * 1000
    by_key = snap.get("db_by_key") or {d["key"]: d for d in snap.get("dbs") or []}
    out = []
    for key, s in (summary or {}).items():
        d = by_key.get(key)
        if not d or not s or not s.get("count") or (s.get("last_ts") or 0) < since_ms:
            continue
        cnt = f'{s["count"]:,}{"+" if s.get("more") else ""}'
        recent = [x.get("msg") or "" for x in (s.get("recent") or [])[:5]]
        out.append({
            "key": f"dblog|{key}", "state": "on", "severity": "bad" if s.get("more") else "warn", "account": d["account"],
            "title": f'[DB 로그] {d.get("label") or d["id"]} — 오류 로그 (24시간 {cnt}건)',
            "text": f'{d["account"]} · {d["region"]} · {d["kind"]} · 최근 {window}분 안에 오류',
            "detail": "\n".join(recent)[:1500], "path": db_path(key) + "#sec-logs",
            "server": key, "server_label": d.get("label") or d["id"], "db_kind": d["kind"],
        })
    return out


# ---------------------------------------------------------------- 조회 실패
def _error_kind(msg: str) -> str:
    m = msg or ""
    if any(x in m for x in ("AccessDenied", "CachedDenied", "Forbidden", "not authorized", "UnauthorizedOperation")):
        return "권한 없음"
    if any(x in m for x in ("ExpiredToken", "InvalidClientTokenId", "NoCredentials", "CredentialError", "NoInstanceRole",
                            "InvalidAccessKeyId", "SignatureDoesNotMatch")):
        return "자격증명 오류"
    return "조회 실패"


def collect_error_alerts(snap: dict) -> list[dict]:
    """계정 · 데이터셋 단위로 묶음 (리전마다 따로 보내지 않음). 세부 조회 권한 없음(ali_partial)은 info."""
    groups: dict = {}
    for e in snap.get("errors") or []:
        kind = _error_kind(e.get("error", ""))
        g = groups.setdefault((e["account"], e["dataset"], kind), {"regions": set(), "sample": e.get("error", "")})
        g["regions"].add(e.get("region") or "-")
    out = []
    for (acct, ds, kind), g in sorted(groups.items()):
        sev = "info" if ds == "ali_partial" else ("bad" if kind == "자격증명 오류" else "warn")
        regs = sorted(g["regions"])
        out.append({
            "key": f"err|{acct}|{ds}", "state": kind, "severity": sev, "account": acct,
            "title": f"[조회 실패] {acct} · {ds} — {kind}",
            "text": f'{len(regs)}개 리전 ({", ".join(regs[:5])}{" …" if len(regs) > 5 else ""}) · {g["sample"][:200]}',
            "path": "/", "server": f"acct:{acct}", "server_label": f"계정 {acct}",
        })
    return out


# ---------------------------------------------------------------- 항목별 계산
def for_topic(topic: str, snap: dict, settings: dict, changes: list[dict] | None = None, options: dict | None = None,
              now: datetime | None = None, db_logs=None) -> list[dict]:
    """데이터 수집 항목 하나의 현재 알림. 변경 이력 항목은 changes(새 이력 행)에서.
    db_logs: () → DB 로그 오류 요약 (DB 로그 항목일 때만 부름 — 로그 조회 비용)."""
    if topic in HISTORY_TOPICS:
        return history_alerts(topic, changes or [], options)
    if topic == "replication":
        delay = int(((settings.get("alicloud") or {}).get("dts_delay_warn_seconds") or 60)) * 1000
        return replication_alerts(snap, delay, options)
    if topic == "events":
        return event_alerts(snap, options, now)
    if topic == "recommendations":
        return recommendation_alerts(snap, settings, options)
    if topic == "collect_errors":
        return collect_error_alerts(snap)
    if topic == "s3":
        return s3_alerts(snap, options)
    if topic == "lambda":
        return lambda_alerts(snap, options)
    if topic == "lb":
        return lb_alerts(snap, options)
    if topic == "db_logs":
        return db_log_alerts(snap, db_logs() if db_logs else {}, options, now)
    return []
