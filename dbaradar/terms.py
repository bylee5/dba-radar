"""클라우드별 용어 → 화면 통일 용어.

AWS · 알리바바 · 사내 VMware 가 같은 기능을 다른 이름으로 부르는 경우, 화면에는 통일 용어 하나를 쓰고
마우스를 올리면 각 클라우드의 원래 용어가 보이게 한다 (템플릿: term('키'), 상태 배지: status_text()).
원본 값(ID · 상태 문자열)은 바꾸지 않고 표시만 통일한다.
"""
from __future__ import annotations

# 키: (통일 용어, {클라우드: 원래 용어}) — 클라우드 순서는 aws → ali → vm
TERMS: dict[str, tuple[str, dict[str, str]]] = {
    "managed": ("관리형 DB", {"aws": "RDS · Aurora · DocumentDB", "ali": "ApsaraDB RDS · PolarDB · MongoDB"}),
    "selfhosted": ("서버 설치형 DB", {"aws": "EC2 설치형", "ali": "ECS 설치형", "vm": "VM"}),
    "server": ("서버", {"aws": "EC2 인스턴스", "ali": "ECS 인스턴스", "vm": "VM"}),
    "cluster": ("클러스터", {"aws": "Aurora · DocumentDB 클러스터", "ali": "PolarDB 클러스터"}),
    "replica": ("읽기 복제본", {"aws": "Read Replica · Aurora Reader", "ali": "읽기 전용 인스턴스 · PolarDB 읽기 노드"}),
    "ha": ("다중 AZ (HA)", {"aws": "Multi-AZ", "ali": "고가용성(HA) 시리즈 · 다중 존"}),
    "region": ("리전", {"aws": "Region", "ali": "Region", "vm": "on-prem"}),
    "az": ("가용 영역", {"aws": "Availability Zone (AZ)", "ali": "Zone", "vm": "ESXi 호스트"}),
    "vpc": ("VPC", {"aws": "VPC", "ali": "VPC", "vm": "데이터센터 / 클러스터"}),
    "subnet": ("서브넷", {"aws": "Subnet · DB 서브넷 그룹", "ali": "VSwitch"}),
    "acl": ("접근 허용 규칙", {"aws": "보안그룹 (Security Group)", "ali": "IP 화이트리스트 (관리형 DB) · 보안그룹 (ECS)",
                           "vm": "사내 방화벽 (수집 안 함)"}),
    "spec": ("인스턴스 사양", {"aws": "인스턴스 클래스 (db.r6g.large · m5.xlarge)", "ali": "인스턴스 규격 (mysql.n2.medium.1 · ecs.c6.large)",
                          "vm": "vCPU / 메모리"}),
    "cpu_mem": ("vCPU · 메모리", {"aws": "인스턴스 클래스 사양", "ali": "인스턴스 규격 사양", "vm": "VM 하드웨어"}),
    "param_group": ("파라미터 그룹", {"aws": "DB 파라미터 그룹 · 클러스터 파라미터 그룹", "ali": "파라미터 템플릿"}),
    "option_group": ("옵션 그룹", {"aws": "옵션 그룹 (Oracle · SQL Server)", "ali": "해당 없음"}),
    "endpoint": ("엔드포인트", {"aws": "Endpoint", "ali": "연결 주소 (Connection String)", "vm": "호스트명"}),
    "lb": ("로드밸런서", {"aws": "ELB (ALB · NLB · GWLB · Classic LB)", "ali": "CLB(예전 SLB) · ALB · NLB"}),
    "private_dns": ("내부 도메인", {"aws": "Route 53 프라이빗 호스팅 영역", "ali": "PrivateZone"}),
    "db_log": ("DB 로그", {"aws": "CloudWatch Logs", "ali": "RDS · PolarDB · MongoDB 로그 API (오류 · 슬로 쿼리)"}),
    "bucket": ("버킷", {"aws": "S3", "ali": "OSS"}),
    "function": ("함수", {"aws": "Lambda", "ali": "Function Compute 3.0"}),
    "replication": ("데이터 복제", {"aws": "DMS (Database Migration Service)", "ali": "DTS (Data Transmission Service)"}),
    "rep_task": ("복제 작업", {"aws": "복제 태스크 (Replication Task)", "ali": "이전 · 동기화 작업 (DTS Job)"}),
    "rep_instance": ("복제 인스턴스", {"aws": "복제 인스턴스 (Replication Instance)", "ali": "DTS 인스턴스"}),
    "full_load": ("전체 로드 %", {"aws": "Full Load 진행률", "ali": "초기화(Full Data) 진행률"}),
    "commit": ("약정", {"aws": "예약 인스턴스 (RI)", "ali": "구독 · 선불 (Subscription · Prepaid)"}),
    "maint_window": ("유지관리 창", {"aws": "Maintenance Window", "ali": "유지관리 시간 (Maintain Time)"}),
    "backup": ("백업", {"aws": "자동 백업 · 스냅샷", "ali": "백업 세트 · 백업 정책"}),
    "backup_days": ("백업 보관(일)", {"aws": "백업 보존 기간", "ali": "백업 보관 일수 (BackupRetentionPeriod)"}),
    "backup_window": ("백업 시간", {"aws": "백업 기간 (Backup Window)", "ali": "백업 시간 (PreferredBackupTime)"}),
    "snapshot": ("스냅샷", {"aws": "DB 스냅샷", "ali": "백업 세트"}),
    "account_id": ("계정 ID", {"aws": "AWS Account ID", "ali": "UID (주 계정 ID)", "vm": "vCenter 주소"}),
    "role": ("역할", {"aws": "IAM 역할", "ali": "RAM 역할"}),
    "deletion_protection": ("삭제 방지", {"aws": "Deletion Protection", "ali": "삭제 보호 (Release Protection)"}),
    "encrypted": ("암호화", {"aws": "스토리지 암호화 (KMS)", "ali": "디스크 암호화 · TDE"}),
    "public_access": ("외부 공개", {"aws": "Publicly Accessible · 공인 IP", "ali": "인터넷 연결 주소 · EIP"}),
    "events": ("이벤트", {"aws": "RDS · DMS 이벤트", "ali": "RDS 이벤트 (DescribeEvents)"}),
}

CLOUD_NAME = {"aws": "AWS", "ali": "알리바바", "vm": "VMware"}

# 상태값 통일 (원래 값은 마우스를 올리면 표시). 키는 소문자.
STATUS_TEXT = {
    # 정상 동작
    "available": "실행 중", "running": "실행 중", "active": "실행 중", "normal": "실행 중", "poweredon": "실행 중",
    "powered_on": "실행 중", "synchronizing": "실행 중", "migrating": "실행 중",
    "healthy": "정상", "in-sync": "정상", "inservice": "정상", "ok": "정상",
    # 중지
    "stopped": "중지", "poweredoff": "중지", "powered_off": "중지", "suspended": "중지", "paused": "중지",
    "suspending": "중지 중", "stopping": "중지 중", "inaccessible": "접근 불가",
    # 작업 중
    "creating": "생성 중", "starting": "시작 중", "rebooting": "재시작 중", "restarting": "재시작 중",
    "modifying": "변경 중", "upgrading": "업그레이드 중", "backing-up": "백업 중", "maintenance": "유지관리 중",
    "deleting": "삭제 중", "releasing": "해제 중", "renaming": "이름 변경 중", "resetting-master-credentials": "암호 변경 중",
    "configuring-enhanced-monitoring": "모니터링 설정 중", "storage-optimization": "스토리지 최적화 중",
    "prechecking": "사전 점검 중", "initializing": "초기화 중", "retrying": "재시도 중", "testing": "점검 중",
    # 완료 · 준비
    "finished": "완료", "load complete": "로드 완료", "table completed": "완료", "created": "준비됨", "ready": "준비됨",
    "notstarted": "시작 전",
    # 오류
    "failed": "오류", "error": "오류", "migrationfailed": "오류", "synchronizationfailed": "오류", "precheckfailed": "오류",
    "initializefailed": "오류", "incompatible-parameters": "파라미터 오류", "incompatible-network": "네트워크 오류",
    "incompatible-option-group": "옵션 그룹 오류", "incompatible-restore": "복원 오류", "storage-full": "스토리지 가득 참",
    "unhealthy": "비정상", "outofservice": "서비스 안 함", "deleted": "삭제됨",
}


_OK_STATUS = ("available", "running", "active", "load complete", "table completed", "in-sync", "healthy", "inservice",
              "normal", "finished")
_BAD_STATUS = ("fail", "error", "stopped", "incompatible", "inaccessible", "storage-full", "unhealthy", "outofservice")


def status_level(status) -> str:
    """상태값 → ok / bad / warn (화면 배지 색 · 알림 심각도 공통)."""
    s = str(status or "").lower()
    if s in _OK_STATUS:
        return "ok"
    if any(x in s for x in _BAD_STATUS):
        return "bad"
    return "warn"


def term_title(key: str) -> str:
    """'AWS: 보안그룹 · 알리바바: IP 화이트리스트' 형식."""
    t = TERMS.get(key)
    if not t:
        return ""
    return "\n".join(f"{CLOUD_NAME[c]}: {v}" for c, v in t[1].items())


def term_text(key: str) -> str:
    t = TERMS.get(key)
    return t[0] if t else key


def status_text(status) -> str:
    s = str(status or "").strip()
    k = s.lower()
    return STATUS_TEXT.get(k) or STATUS_TEXT.get(k.replace(" ", "").replace("_", "")) or s


def cloud_of(row: dict) -> str:
    """행이 어느 클라우드 것인지: aws / ali / vm."""
    if row.get("cloud") == "ali":
        return "ali"
    if row.get("kind") == "VM" or row.get("region") == "on-prem":
        return "vm"
    return "aws"
