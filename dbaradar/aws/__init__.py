"""AWS 조회 (읽기 전용).

모듈 구성
  session      계정별 세션 (인스턴스 역할 / 프로파일 / AssumeRole · Role 체이닝)
  guard        권한 없음(AccessDenied) 기억 — 같은 계정의 다른 리전은 다시 호출하지 않음
  rds          RDS · Aurora · DocumentDB · Neptune
  ec2          EC2 설치형 DB, 보안그룹 규칙
  route53      프라이빗 호스팅 영역 레코드
  logs         CloudWatch Logs
  maintenance  유지관리 대기 작업 · 권장사항
  dms          DMS 복제 인스턴스 · 작업 · 엔드포인트
  events       RDS · DMS 이벤트 · 이벤트 구독
  elb          로드밸런서 대상
  s3, lambdas  S3 버킷 · Lambda 함수
  metrics      CloudWatch 지표 → 차트

모든 collect_* 함수는 (acct: AccountSession, region: str, settings: dict) -> list[dict] 형태이고,
Service 는 이 패키지를 수집기 묶음(api)으로 쓴다 (데모 · 테스트는 가짜 세션만 바꿔 같은 코드를 실행).
"""
from .dms import collect_dms, collect_dms_metrics, dms_events, dms_task_detail
from .ec2 import collect_ec2_db, collect_sg_rules
from .elb import collect_elb
from .events import collect_event_subs, collect_events
from .guard import DENIED_TTL, CachedDenied, clear_denied, guarded, is_denied
from .lambdas import clear_metric_cache, collect_lambda, lambda_metrics_period
from .logs import classify_log_group, collect_log_groups, fetch_log_events, list_log_streams
from .maintenance import collect_maintenance, collect_recommendations
from .rds import collect_rds, reserved_coverage
from .route53 import collect_route53
from .s3 import collect_s3
from .session import AccountSession, CredentialError, merge_auth, paginate

__all__ = [
    "AccountSession", "CredentialError", "merge_auth", "paginate",
    "DENIED_TTL", "CachedDenied", "clear_denied", "guarded", "is_denied",
    "collect_rds", "reserved_coverage", "collect_ec2_db", "collect_sg_rules", "collect_route53",
    "collect_log_groups", "classify_log_group", "list_log_streams", "fetch_log_events",
    "collect_maintenance", "collect_recommendations",
    "collect_dms", "collect_dms_metrics", "dms_events", "dms_task_detail",
    "collect_events", "collect_event_subs", "collect_elb",
    "collect_s3", "collect_lambda", "lambda_metrics_period", "clear_metric_cache",
]
