"""알림을 만들 때 고를 수 있는 항목.

알림 하나 = 항목(지표 또는 데이터 수집 항목) + 조건 + 대상(계정 · 유형) + 받는 곳(Slack 대상) + 반복 · 해소 · 조용한 시간.
  지표(source=metric)     CloudWatch 임계값 — metrics.METRICS
  데이터(source=data)     수집 결과 · 변경 이력 — alerts.for_topic
"""
from __future__ import annotations

from .alerts import DB_LOG_WINDOWS, EVENT_CATEGORIES, LAMBDA_CHECKS, S3_CHECKS
from .metrics import METRICS, TARGET_KINDS

DB_KINDS = ("RDS", "Aurora", "DocDB", "Neptune", "EC2", "VM", "AliRDS", "PolarDB", "AliMongo", "ECS")

# 지표: 자주 쓰는 다섯 가지를 먼저, 나머지는 '더 보기'
METRIC_MAIN = ("cpu", "disk_used", "mem_used", "iops", "net")
METRIC_MORE = tuple(k for k in METRICS if k not in METRIC_MAIN)
METRIC_DEFAULTS = {"cpu": 80, "disk_used": 80, "mem_used": 90, "iops": 3000, "net": 100, "mem_free": 512,
                   "conn": 500, "replica_lag": 60}

# 데이터 수집 항목. options: 화면에서 고를 수 있는 세부 선택 {이름: (설명, [(값, 표시)], 기본값)}
DATA_TOPICS = {
    "replication": {
        "name": "DMS · DTS 복제", "icon": "⇄",
        "desc": "복제 작업 오류 · 중지 · 테이블 오류 · 지연 — 마지막 오류 내용과 중지 사유를 함께 보냄",
        "options": {"sources": ("복제 서비스", [("dms", "AWS DMS"), ("dts", "알리바바 DTS")], ["dms", "dts"])},
        "kinds": False, "history": False},
    "domain": {
        "name": "내부 도메인 변경", "icon": "◎",
        "desc": "Route 53 · PrivateZone 레코드 추가 · 삭제 · 값 변경 (변경 이력에 새로 생긴 것만, 한 번씩)",
        "options": {"changes": ("변경 종류", [("created", "추가"), ("deleted", "삭제"), ("modified", "값 변경")],
                                ["created", "deleted", "modified"])},
        "kinds": False, "history": True},
    "inventory": {
        "name": "DB 인벤토리 서버 추가 · 삭제", "icon": "▤",
        "desc": "DB 인벤토리에 서버(DB)가 새로 생기거나 사라짐 (변경 이력에 새로 생긴 것만, 한 번씩)",
        "options": {"changes": ("변경 종류", [("created", "추가"), ("deleted", "삭제")], ["created", "deleted"])},
        "kinds": True, "history": True},
    "events": {
        "name": "이벤트", "icon": "⚡",
        "desc": "AWS RDS · DMS · EC2 예약 이벤트 · 알리바바 RDS 이벤트 — 최근 24시간 안에 생긴 것을 한 번씩",
        "options": {"categories": ("이벤트 범주 (비우면 전부)", [(k, v[0]) for k, v in EVENT_CATEGORIES.items()],
                                   ["failure", "failover", "low storage"])},
        "kinds": True, "history": False},
    "recommendations": {
        "name": "권장사항", "icon": "✓",
        "desc": "AWS RDS 권장사항(진행 중) · 자체 점검 (퍼블릭 · 미암호화 · 백업 · 화이트리스트 …)",
        "options": {"sources": ("권장사항 종류", [("aws", "AWS RDS 권장사항"), ("checks", "자체 점검")], ["aws", "checks"])},
        "kinds": True, "history": False},
    "db_logs": {
        "name": "DB 로그 오류", "icon": "≣",
        "desc": "DB 오류 로그(엔진별 오류 필터 — 인벤토리 '오류' 링크와 같은 규칙)에 최근 오류가 있으면 · 최근 오류 5줄을 함께 보냄. "
                "AWS: CloudWatch Logs 로 내보낸 오류 로그, 알리바바: DB 로그 API",
        "options": {}, "select": {"window": ("마지막 오류가", [(str(m), f"최근 {m // 60}시간 안" if m >= 60 else f"최근 {m}분 안")
                                                              for m in DB_LOG_WINDOWS], "60")},
        "kinds": True, "history": False},
    "s3": {
        "name": "S3 · OSS 버킷", "icon": "▢",
        "desc": "버킷 설정 점검 — 공개 · 공개 차단 꺼짐 · 기본 암호화 없음 · 버전 관리 꺼짐",
        "options": {"checks": ("점검", [(k, v[0]) for k, v in S3_CHECKS.items()], ["public", "no_encryption"])},
        "kinds": False, "history": False},
    "lambda": {
        "name": "Lambda · FC 함수", "icon": "λ",
        "desc": "최근 24시간 오류 · 스로틀 (Lambda 지표를 수집할 때), 지원 종료 · 종료 예정 런타임",
        "options": {"checks": ("점검", [(k, v[0]) for k, v in LAMBDA_CHECKS.items()], ["errors", "deprecated"]),
                    "scope": ("범위 (비우면 전부)", [("db", "DB 와 연결된 함수만")], [])},
        "kinds": False, "history": False},
    "lb": {
        "name": "로드밸런서", "icon": "⇶",
        "desc": "비정상 대상(헬스 체크 실패 — 대상 · 사유 포함), 인터넷 공개 로드밸런서가 DB 로 연결",
        "options": {"checks": ("점검", [("unhealthy", "비정상 대상"), ("public_db", "인터넷 공개 LB → DB")], ["unhealthy", "public_db"]),
                    "scope": ("범위 (비우면 전부)", [("db", "DB 로 연결된 대상 그룹만")], ["db"])},
        "kinds": False, "history": False},
    "db_config": {
        "name": "DB 설정 변경", "icon": "⚙", "more": True,
        "desc": "퍼블릭 · 암호화 · 보안그룹 · 삭제 방지 · 백업 보관 · 상태 · 엔진 버전 등 중요한 설정 변경 (한 번씩)",
        "options": {}, "kinds": True, "history": True},
    "collect_errors": {
        "name": "조회 실패", "icon": "!", "more": True,
        "desc": "계정 · 데이터셋 조회 실패 (권한 만료 · 자격증명 오류) — 계정 · 데이터셋 단위로 묶어서",
        "options": {}, "kinds": False, "history": False},
}
DATA_MAIN = tuple(k for k, v in DATA_TOPICS.items() if not v.get("more"))
DATA_MORE = tuple(k for k, v in DATA_TOPICS.items() if v.get("more"))


def item_of(a: dict) -> str:
    """알림 설정 → 항목 키 (metric:cpu · data:replication)."""
    return f'metric:{a.get("metric")}' if a.get("source") == "metric" else f'data:{a.get("topic")}'


def item_name(a: dict) -> str:
    if a.get("source") == "metric":
        return (METRICS.get(a.get("metric")) or {}).get("name", a.get("metric") or "")
    return (DATA_TOPICS.get(a.get("topic")) or {}).get("name", a.get("topic") or "")


def kinds_for(a: dict) -> tuple:
    """이 알림에서 고를 수 있는 대상 유형 (없으면 유형 필터 없음)."""
    if a.get("source") == "metric":
        return TARGET_KINDS
    return DB_KINDS if (DATA_TOPICS.get(a.get("topic")) or {}).get("kinds") else ()


def default_name(a: dict) -> str:
    if a.get("source") == "metric":
        m = METRICS.get(a.get("metric")) or {}
        op = "이상" if a.get("op", ">=") == ">=" else "이하"
        thr = a.get("threshold")
        thr = int(thr) if isinstance(thr, float) and thr.is_integer() else thr
        unit = m.get("unit", "")
        return f'{m.get("name", "")} {thr}{unit if unit == "%" else " " + unit} {op}'
    return item_name(a)


def condition_text(a: dict) -> str:
    """표에 보일 조건 요약."""
    if a.get("source") == "metric":
        return f'{default_name(a)} · 최근 {a.get("minutes", 10)}분 평균'
    t = DATA_TOPICS.get(a.get("topic")) or {}
    parts = []
    for k, (label, choices, _) in (t.get("options") or {}).items():
        vals = (a.get("options") or {}).get(k)
        if vals:
            names = dict(choices)
            if len(vals) < len(choices):
                parts.append(", ".join(names.get(v, v) for v in vals))
    for k, (label, choices, _) in (t.get("select") or {}).items():
        v = (a.get("options") or {}).get(k)
        if v:
            parts.append(f"{label} {dict(choices).get(str(v), v)}")
    sev = a.get("min_severity") or "info"
    if sev != "info":
        parts.append({"warn": "주의 이상", "bad": "심각만"}[sev])
    return " · ".join(parts) or "전부"
