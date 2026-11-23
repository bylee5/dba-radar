"""리소스 변경 이력: 스냅샷을 SQLite 에 저장하고 이전 상태와 비교해 신규/삭제/변경을 기록한다.

오탐 방지
- 조회에 실패한 (데이터셋, 계정, 리전) 범위의 리소스는 '삭제' 로 판단하지 않는다.
- backing-up / modifying 같은 일시적 상태는 비교하지 않는다 (마지막 안정 상태 유지).
- 로그 용량처럼 계속 변하는 값은 추적하지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

# 추적 필드: (필드, 화면 라벨)
DB_FIELDS = [
    ("status", "상태"), ("engine", "엔진"), ("engine_version", "엔진 버전"), ("class", "클래스/타입"),
    ("storage", "스토리지"), ("multi_az", "Multi-AZ"), ("endpoint", "엔드포인트"), ("port", "포트"),
    ("private_ip", "Private IP"), ("public_ip", "Public IP"), ("vpc_id", "VPC"), ("subnets", "서브넷"),
    ("security_groups", "보안그룹"), ("public", "퍼블릭 액세스"), ("encrypted", "암호화"),
    ("backup_retention", "백업 보관(일)"), ("log_exports", "로그 내보내기"), ("parameter_group", "파라미터 그룹"),
    ("members", "클러스터 멤버"), ("deletion_protection", "삭제 방지"), ("domains", "내부 도메인"), ("elb", "로드밸런서"),
    ("maintenance_window", "유지관리 창(UTC)"), ("auto_minor_upgrade", "자동 마이너 업그레이드"),
    ("ca_cert", "CA 인증서"), ("tags", "태그"),
    ("option_groups", "옵션 그룹"), ("master_username", "마스터 사용자 이름"), ("storage_type", "스토리지 유형"),
    ("storage_throughput", "스토리지 처리량"), ("max_storage", "최대 스토리지 임계값"),
    ("monitoring_interval", "향상된 모니터링 간격(초)"), ("db_insights_mode", "모니터링 유형"),
    ("pi_enabled", "Performance Insights"), ("pi_retention", "PI 보존 기간(일)"),
]
LOG_FIELDS = [("retention_days", "보관 기간(일)"), ("kms", "KMS 암호화"), ("log_class", "로그 클래스")]
R53_FIELDS = [("values", "값"), ("ttl", "TTL"), ("alias", "Alias")]
DMS_FIELDS = {
    "instance": [("status", "상태"), ("class", "클래스"), ("engine_version", "엔진 버전"), ("storage", "스토리지(GiB)"),
                 ("multi_az", "Multi-AZ"), ("public", "퍼블릭"), ("vpc_id", "VPC")],
    "task": [("status", "상태"), ("migration_type", "유형"), ("source", "소스"), ("target", "타깃"), ("instance", "복제 인스턴스")],
    "serverless": [("status", "상태"), ("migration_type", "유형"), ("source", "소스"), ("target", "타깃")],
    "endpoint": [("server", "서버"), ("port", "포트"), ("database", "DB"), ("engine", "엔진"), ("ssl", "SSL"),
                 ("status", "상태")],
}
FIELD_LABELS = {f: l for f, l in DB_FIELDS + LOG_FIELDS + R53_FIELDS + [x for v in DMS_FIELDS.values() for x in v]}

STABLE_STATUS = ("available", "stopped", "running", "failed", "incompatible", "inaccessible", "storage-full",
                 "ready", "active", "deleting", "normal")

TYPE_LABELS = {
    "RDS": "RDS", "Aurora": "Aurora", "DocDB": "DocDB", "Neptune": "Neptune", "EC2": "EC2 DB", "VM": "VM DB",
    "AliRDS": "알리바바 RDS", "PolarDB": "PolarDB", "AliMongo": "알리바바 MongoDB",
    "ECS": "ECS DB",
    "LogGroup": "로그 그룹", "Route53": "도메인 레코드",
    "DMS-instance": "DMS 복제 인스턴스", "DMS-task": "DMS 태스크", "DMS-serverless": "DMS Serverless",
    "DMS-endpoint": "DMS 엔드포인트",
}


def _norm(v):
    if isinstance(v, (list, tuple, set)):
        return sorted(str(x) for x in v)
    if isinstance(v, datetime):
        return v.isoformat()
    return v


SKIP = "__skip__"  # 이번 조회에서는 비교하지 않음 (일시적 상태, 조회 실패 등)


def _stable_status(s):
    s = str(s or "").lower()
    return s if s.startswith(STABLE_STATUS) else SKIP


def fingerprints(snap: dict, skip_domains: bool, skip_elb: bool = False) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for d in snap["dbs"]:
        data = {f: _norm(d.get(f)) for f, _ in DB_FIELDS}
        data["status"] = _stable_status(d.get("status"))
        data["tags"] = sorted(f"{k}={v}" for k, v in (d.get("tags") or {}).items())
        data["domains"] = SKIP if skip_domains else sorted(x["name"] for x in d.get("domains", []))
        data["elb"] = SKIP if skip_elb else sorted({f'{x["lb_name"]}/{x["tg_name"] or "-"}' for x in d.get("elb", [])})
        out[d["key"]] = {"rtype": d["kind"], "account": d["account"], "region": d["region"],
                         "name": d.get("label") or d["id"], "dataset": {"EC2": "ec2", "VM": "vm", "AliRDS": "ali_rds", "PolarDB": "ali_polardb", "AliMongo": "ali_mongo",
                                                        "ECS": "ali_ecs"}.get(d["kind"], "rds"),
                         "data": data}
    for g in snap["logs"]:
        out[f'log|{g["account"]}|{g["region"]}|{g["name"]}'] = {
            "rtype": "LogGroup", "account": g["account"], "region": g["region"], "name": g["name"], "dataset": "logs",
            "data": {f: _norm(g.get(f)) for f, _ in LOG_FIELDS}}
    for r in snap["records"]:
        out[f'r53|{r["account"]}|{r["zone_id"]}|{r["name"]}|{r["rtype"]}|{r.get("routing", "")}'] = {
            "rtype": "Route53", "account": r["account"], "region": "global", "name": f'{r["name"]} ({r["rtype"]})',
            "dataset": "route53", "data": {f: _norm(r.get(f)) for f, _ in R53_FIELDS}}
    for x in snap["dms"]:
        fields = DMS_FIELDS.get(x["kind"], [])
        data = {f: _norm(x.get(f)) for f, _ in fields}
        if "status" in data and x["kind"] != "endpoint":
            data["status"] = _stable_status(x.get("status"))
        out[f'dms|{x["account"]}|{x["region"]}|{x["kind"]}|{x["id"]}'] = {
            "rtype": f'DMS-{x["kind"]}', "account": x["account"], "region": x["region"], "name": x["id"],
            "dataset": "dms", "data": data}
    return out


def fmt(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "예" if v else "아니오"
    if isinstance(v, list):
        return ", ".join(v) if v else "(없음)"
    return str(v)


class History:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.Lock()
        self._last_sig = None
        with self._conn() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY, rtype TEXT, account TEXT, region TEXT, name TEXT, dataset TEXT,
                data TEXT, first_seen TEXT, last_seen TEXT, deleted_at TEXT);
            CREATE TABLE IF NOT EXISTS changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, change TEXT, key TEXT, rtype TEXT,
                account TEXT, region TEXT, name TEXT, field TEXT, old TEXT, new TEXT);
            CREATE INDEX IF NOT EXISTS ix_changes_ts ON changes(ts);
            CREATE INDEX IF NOT EXISTS ix_changes_key ON changes(key);
            """)

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    # ------------------------------------------------------------------ 기록
    def record(self, snap: dict) -> int:
        """스냅샷을 이전 상태와 비교해 변경을 기록. 반환: 기록된 변경 수."""
        errors = snap.get("errors", [])
        failed = {(e["dataset"], e["account"], e["region"]) for e in errors}
        failed_accounts = {e["account"] for e in errors if e["dataset"] == "regions"}
        ok_scopes = {tuple(s) for s in snap.get("scopes", [])} - failed
        fps = fingerprints(snap, skip_domains=any(e["dataset"] == "route53" for e in errors),
                           skip_elb=any(e["dataset"] == "elb" for e in errors))

        sig = hashlib.sha1(json.dumps([fps, sorted(ok_scopes)], sort_keys=True, default=str).encode()).hexdigest()
        with self._lock:
            if sig == self._last_sig:
                return 0
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            n = 0
            with self._conn() as c:
                existing = {r["key"]: r for r in c.execute("SELECT * FROM state")}
                baseline = not existing
                if baseline:
                    c.execute("INSERT OR REPLACE INTO meta VALUES ('baseline_at', ?)", (now,))

                def log(change, key, fp, field=None, old=None, new=None):
                    c.execute("INSERT INTO changes (ts, change, key, rtype, account, region, name, field, old, new) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (now, change, key, fp["rtype"], fp["account"], fp["region"], fp["name"], field,
                               None if old is None else fmt(old), None if new is None else fmt(new)))

                for key, fp in fps.items():
                    old = existing.get(key)
                    if old is None or old["deleted_at"]:
                        c.execute("INSERT OR REPLACE INTO state VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                                  (key, fp["rtype"], fp["account"], fp["region"], fp["name"], fp["dataset"],
                                   json.dumps(fp["data"], default=str), now, now))
                        if not baseline:
                            log("created", key, fp)
                            n += 1
                        continue
                    prev = json.loads(old["data"])
                    merged = dict(prev)
                    for f, v in fp["data"].items():
                        if v == SKIP:  # 일시적 상태 / 비교 생략 → 이전 값 유지
                            continue
                        merged[f] = v
                        if f in prev and prev[f] != SKIP and prev[f] != v:
                            log("modified", key, fp, f, prev[f], v)
                            n += 1
                    c.execute("UPDATE state SET data=?, name=?, last_seen=? WHERE key=?",
                              (json.dumps(merged, default=str), fp["name"], now, key))

                for key, old in existing.items():
                    if key in fps or old["deleted_at"]:
                        continue
                    scope = (old["dataset"], old["account"], old["region"])
                    if scope not in ok_scopes or old["account"] in failed_accounts:
                        continue  # 이번에 조회하지 못한 범위 → 삭제로 판단하지 않음
                    c.execute("UPDATE state SET deleted_at=? WHERE key=?", (now, key))
                    log("deleted", key, dict(old))
                    n += 1
            self._last_sig = sig
            return n

    # ------------------------------------------------------------------ 조회
    def baseline_at(self) -> str | None:
        with self._conn() as c:
            r = c.execute("SELECT v FROM meta WHERE k='baseline_at'").fetchone()
            return r["v"] if r else None

    def changes(self, days: int | None = 7, key: str | None = None, limit: int = 5000) -> list[dict]:
        q, args = "SELECT * FROM changes WHERE 1=1", []
        if days:
            q += " AND ts >= ?"
            args.append((datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds"))
        if key:
            q += " AND key = ?"
            args.append(key)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        with self._conn() as c:
            rows = [dict(r) for r in c.execute(q, args)]
        for r in rows:
            r["ts"] = datetime.fromisoformat(r["ts"])
            r["field_label"] = FIELD_LABELS.get(r["field"], r["field"] or "")
            r["type_label"] = TYPE_LABELS.get(r["rtype"], r["rtype"])
        return rows

    def max_change_id(self) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COALESCE(MAX(id), 0) FROM changes").fetchone()[0])

    def changes_after(self, last_id: int, limit: int = 500) -> list[dict]:
        """id 가 last_id 보다 큰 변경 (오래된 것부터) — 알림에서 '새로 생긴 변경' 만 고를 때."""
        with self._conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM changes WHERE id > ? ORDER BY id LIMIT ?", (last_id, limit))]
        for r in rows:
            r["ts"] = datetime.fromisoformat(r["ts"])
            r["field_label"] = FIELD_LABELS.get(r["field"], r["field"] or "")
            r["type_label"] = TYPE_LABELS.get(r["rtype"], r["rtype"])
        return rows

    def recent_new_keys(self, days: int = 7) -> set[str]:
        """기준선 이후 최근 N일 안에 처음 발견된 리소스 키."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        with self._conn() as c:
            return {r["key"] for r in c.execute(
                "SELECT DISTINCT key FROM changes WHERE change='created' AND ts >= ?", (since,))}
