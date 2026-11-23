"""자체 점검: 수집된 정보만으로 판단하는 DB 운영 권장사항 (추가 AWS 권한 불필요)."""
from __future__ import annotations

from datetime import datetime, timezone

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "informational": 3}


def _top_level(d):
    return d["role"] == "cluster" or not d.get("cluster_id")


def run_checks(snap: dict, settings: dict) -> list[dict]:
    conf = settings.get("checks") or {}
    min_backup = int(conf.get("min_backup_retention_days", 7))
    ca_warn_days = int(conf.get("ca_expiry_warn_days", 90))
    required_tags = list((settings.get("tags") or {}).get("required") or [])
    now = datetime.now(timezone.utc)
    out: list[dict] = []

    def add(d, sev, check, detail):
        out.append({"account": d["account"], "region": d["region"], "kind": d["kind"], "db_key": d["key"],
                    "db_label": d["label"], "severity": sev, "check": check, "detail": detail})

    for d in snap["dbs"]:
        managed = d["kind"] not in ("EC2", "VM", "ECS")
        ali = d.get("cloud") == "ali"
        if d.get("public"):
            add(d, "high", "퍼블릭 액세스", "인터넷에서 접근 가능한 설정입니다." if managed else f'공인 IP {d.get("public_ip")} 가 할당되어 있습니다.')
        if d.get("encrypted") is False and (_top_level(d) or d["kind"] == "RDS"):
            add(d, "high", "스토리지 미암호화", "저장 데이터가 암호화되어 있지 않습니다. (스냅샷 복원으로만 변경 가능)")
        vt = d.get("ca_valid_till")
        if vt:
            days = (vt - now).days
            if days < ca_warn_days:
                add(d, "high" if days < 30 else "medium", "CA 인증서 만료 임박",
                    f'{d.get("ca_cert")} 만료까지 {days}일 ({vt:%Y-%m-%d})')
        if not _top_level(d):
            continue  # 아래 항목은 클러스터/단독 인스턴스 단위로만 판단
        if managed and d.get("deletion_protection") is False:
            add(d, "medium", "삭제 방지 꺼짐", "실수로 삭제될 수 있습니다.")
        if managed and d.get("backup_retention") is not None and d["backup_retention"] < min_backup:
            add(d, "medium", "백업 보관 기간 짧음", f'{d["backup_retention"]}일 (기준 {min_backup}일 이상)')
        if d["kind"] != "VM" and not ali and not d.get("log_exports") and not d.get("log_groups"):
            add(d, "low", "CloudWatch 로그 미수집", "로그 내보내기 또는 수집된 로그 그룹이 없습니다.")
        if managed and d.get("auto_minor_upgrade") is False:
            add(d, "informational", "자동 마이너 버전 업그레이드 꺼짐", "보안 패치가 자동 적용되지 않습니다.")
        if ali and managed and d.get("whitelist") and any(c in ("0.0.0.0", "0.0.0.0/0") for c in d["whitelist"]):
            add(d, "high", "IP 화이트리스트 전체 허용", "알리바바 IP 화이트리스트에 0.0.0.0/0 이 있습니다.")
        if ali and d.get("expire_time") and d.get("pay_type") in ("Prepaid", "PrePaid", "PrePay"):
            left = (d["expire_time"] - now).days
            if left < 30:
                add(d, "high" if left < 7 else "medium", "구독(선불) 만료 임박", f'{left}일 남음 ({d["expire_time"]:%Y-%m-%d}) — 자동 갱신 확인')
        missing = [t for t in required_tags if t not in (d.get("tags") or {})]
        if missing:
            add(d, "low", "필수 태그 누락", ", ".join(missing))

    for d in snap["dbs"]:
        pub = sorted({x["lb_name"] for x in d.get("elb", []) if x["scheme"] == "internet-facing"})
        if pub:
            add(d, "high", "인터넷 공개 로드밸런서 대상", "인터넷에서 접근 가능한 LB 의 대상입니다: " + ", ".join(pub))
        bad = sorted({f'{x["lb_name"]}/{x["tg_name"] or "-"} ({x["health"]})' for x in d.get("elb", [])
                      if x["health"] not in ("healthy", "inservice", "unused", "")})
        if bad:
            add(d, "medium", "로드밸런서 헬스 체크 비정상", ", ".join(bad[:5]) + (" 외" if len(bad) > 5 else ""))

    by_cluster = {(d["account"], d["region"], d["id"]): d for d in snap["dbs"] if d["role"] == "cluster"}
    for d in snap["dbs"]:
        if d["kind"] in ("EC2", "VM") or d.get("cloud") == "ali" or not _top_level(d) or d.get("subs") is None:
            continue
        if not d["subs"]:
            add(d, "low", "이벤트 구독 없음", "장애·페일오버·스토리지 부족 등 이벤트 알림을 받지 못할 수 있습니다.")
    for e in snap.get("events", []):
        if e.get("db_key") and "failure" in e["categories"]:
            d = snap["db_by_key"].get(e["db_key"])
            if d:
                add(d, "medium", "최근 장애 이벤트", f'{e["date"]:%m-%d %H:%M} UTC · {e["message"]}')

    for g in snap["logs"]:
        if not g.get("retention_days") and g.get("db_key"):
            d = snap["db_by_key"].get(g["db_key"])
            if d:
                add(d, "low", "로그 보관 기간 무기한", f'{g["name"]} ({g["stored_bytes"] / 1024 ** 3:.1f} GB)')

    out.sort(key=lambda x: (SEVERITY_ORDER.get(x["severity"], 9), x["check"], x["account"], x["db_label"]))
    return out
