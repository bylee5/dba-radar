"""스냅샷 · 변경 이력 → 알림 목록.

알림 = {"key": 중복 판정 키, "state": 상태(바뀌면 다시 알림), "event": 종류, "severity": bad|warn|info,
        "account", "title", "text", "path": 화면 링크(사이트 주소 뒤)}

종류(event)
  changes         DB 신규 · 삭제 · 중요한 설정 변경 (변경 이력 테이블의 새 행 — 한 번만 알림)
  replication     데이터 복제 작업 오류 · 중지 · 테이블 오류 · 지연 (DMS · DTS)
  checks          권장사항 점검 중 심각도 '높음' (퍼블릭 · 미암호화 · 화이트리스트 전체 허용 …)
  collect_errors  계정 · 데이터셋 조회 실패 (권한 만료 · 자격증명 오류 등)
  metrics         지표 임계값 (CPU · 메모리 · 디스크 · IOPS · 네트워크 …) — notify/metrics.py, 별도 점검 주기
"""
from __future__ import annotations

from urllib.parse import quote

from ..checks import run_checks
from ..terms import status_level

EVENTS = ("changes", "replication", "checks", "collect_errors", "metrics")
MAIN_EVENTS = ("changes", "replication", "checks", "collect_errors")  # 수집 후 판정
SEVERITY_RANK = {"info": 0, "warn": 1, "bad": 2}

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


def db_path(key: str) -> str:
    return "/db?key=" + quote(key, safe="")


def change_alerts(rows: list[dict], fields_skip=CHANGE_FIELD_SKIP) -> list[dict]:
    """변경 이력 행(History.changes_after) → 알림. 각 행은 id 로 한 번만 보낸다."""
    out = []
    for c in rows:
        if c["change"] == "modified" and (c.get("field") in fields_skip):
            continue
        is_db = c["rtype"] in DB_RTYPES
        if c["change"] == "created":
            sev, what = "info", "신규"
        elif c["change"] == "deleted":
            sev, what = ("bad" if is_db else "warn"), "삭제"
        else:
            f = c.get("field") or ""
            sev = CHANGE_FIELD_SEVERITY.get(f, "info")
            if f == "public" and str(c.get("new")) in ("예", "True"):
                sev = "bad"
            elif f == "public":
                sev = "info"
            if f == "encrypted" and str(c.get("new")) not in ("아니오", "False"):
                sev = "info"
            what = f'{c.get("field_label") or f}: {c.get("old") or "-"} → {c.get("new") or "-"}'
        out.append({
            "key": f'chg|{c["id"]}', "state": "once", "event": "changes", "severity": sev, "account": c["account"],
            "title": f'[{c.get("type_label") or c["rtype"]}] {c["name"]} {"변경" if c["change"] == "modified" else what}',
            "text": f'{c["account"]} · {c["region"]}' + (f" · {what}" if c["change"] == "modified" else ""),
            "path": db_path(c["key"]) if is_db and c["change"] != "deleted" else "/changes",
            "server": c["key"], "server_label": c["name"],
        })
    return out


def replication_alerts(snap: dict, delay_warn_ms: int = 60_000) -> list[dict]:
    out = []
    for t in snap.get("dms") or []:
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
            "key": f'dms|{t["account"]}|{t["region"]}|{t["id"]}', "state": state, "event": "replication",
            "severity": "bad", "account": t["account"],
            "title": f'[DMS] 복제 작업 {t["id"]} {t.get("status") or ""}'.strip() + (f" · 테이블 오류 {errored}" if errored else ""),
            "text": f'{t["account"]} · {t["region"]}' + (f' · {t.get("migration_type")}' if t.get("migration_type") else ""),
            "detail": detail[:1500], "path": "/replication?src=dms",
            "server": f'dms:{t["account"]}:{t["region"]}:{t["id"]}', "server_label": f'DMS {t["id"]}',
        })
    for j in snap.get("dts") or []:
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
            "key": f'dts|{j["account"]}|{j["region"]}|{j["id"]}', "state": state, "event": "replication",
            "severity": sev, "account": j["account"], "title": f"[DTS] 복제 작업 {name} {head}",
            "text": f'{j["account"]} · {j["region"]}' + (f' · {j.get("job_type")}' if j.get("job_type") else ""),
            "detail": (f'오류: {j["error"]}' if j.get("error") else "")[:1500], "path": "/replication?src=dts",
            "server": f'dts:{j["account"]}:{j["region"]}:{j["id"]}', "server_label": f"DTS {name}",
        })
    return out


def check_alerts(snap: dict, settings: dict) -> list[dict]:
    out = []
    for c in run_checks(snap, settings):
        sev = CHECK_SEVERITY.get(c["severity"], "info")
        out.append({
            "key": f'chk|{c["db_key"]}|{c["check"]}', "state": "on", "event": "checks", "severity": sev,
            "account": c["account"], "title": f'[점검] {c["db_label"]} — {c["check"]}',
            "text": f'{c["account"]} · {c["region"]} · {c["detail"]}'[:300], "path": db_path(c["db_key"]),
            "server": c["db_key"], "server_label": c["db_label"],
        })
    return out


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
            "key": f"err|{acct}|{ds}", "state": kind, "event": "collect_errors", "severity": sev, "account": acct,
            "title": f"[조회 실패] {acct} · {ds} — {kind}",
            "text": f'{len(regs)}개 리전 ({", ".join(regs[:5])}{" …" if len(regs) > 5 else ""}) · {g["sample"][:200]}',
            "path": "/", "server": f"acct:{acct}", "server_label": f"계정 {acct}",
        })
    return out


def build(snap: dict, settings: dict, new_changes: list[dict], events=EVENTS) -> list[dict]:
    """설정에서 켠 종류만 모아 반환. changes 는 새 이력 행, 나머지는 현재 상태(진행 중인 문제). metrics 는 따로 (metrics.py)."""
    out: list[dict] = []
    if "changes" in events:
        out += change_alerts(new_changes)
    if "replication" in events:
        delay = int(((settings.get("alicloud") or {}).get("dts_delay_warn_seconds") or 60)) * 1000
        out += replication_alerts(snap, delay)
    if "checks" in events:
        out += check_alerts(snap, settings)
    if "collect_errors" in events:
        out += collect_error_alerts(snap)
    for a in out:
        a.setdefault("policy", f'event:{a["event"]}')   # 알림별 정책 (policy.py)
    return out
