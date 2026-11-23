"""알리바바 클라우드 조회 (읽기 전용, SDK 없음).

모듈 구성
  client   API 클라이언트 · 자격증명 (ECS RAM 역할 / OIDC / CLI 프로파일 / 환경변수 → AssumeRole)
  base     수집기 공통 (리전 미지원 처리 · 세부 조회 권한 없음 기록 · 공통 행 · IP 화이트리스트)
  rds      ApsaraDB RDS
  polardb  PolarDB
  mongo    ApsaraDB for MongoDB
  ecs      ECS 설치형 DB + 보안그룹
  dts      DTS 데이터 이전 · 동기화 작업

관리형 DB 의 IP 화이트리스트는 접속 검사에서 보안그룹처럼 평가할 수 있도록 같은 형식으로 함께 반환한다.
"""
from .base import PARTIAL_DENIED, partial_denied
from .client import (AUTH_KEYS, CLOUD, DATASETS, DB_DATASETS, KINDS, AliAccount, AliError, accounts, dig,
                     merge_auth)
from .dts import collect_dts
from .ecs import collect_ecs, ecs_conf
from .mongo import collect_mongo
from .polardb import collect_polardb
from .rds import collect_rds

# 데이터셋 이름 → 수집 함수 (Service 가 계정 × 리전마다 호출)
COLLECTORS = {"ali_rds": collect_rds, "ali_polardb": collect_polardb, "ali_mongo": collect_mongo,
              "ali_ecs": collect_ecs, "ali_dts": collect_dts}

__all__ = ["AUTH_KEYS", "CLOUD", "COLLECTORS", "DATASETS", "DB_DATASETS", "KINDS", "PARTIAL_DENIED", "AliAccount",
           "AliError", "accounts", "collect_dts", "collect_ecs", "collect_mongo", "collect_polardb", "collect_rds",
           "dig", "ecs_conf", "merge_auth", "partial_denied"]
