"""클라우드 공통 도구: 행 키, 호스트 정규화, 엔진 추정 · 제외, 서버 설치형 DB 판단 규칙.

AWS · 알리바바 · VMware 수집기가 함께 쓴다 (클라우드 SDK 에 의존하지 않음).
"""
from __future__ import annotations

import fnmatch


def tags_to_dict(tags) -> dict:
    return {t["Key"]: t["Value"] for t in (tags or [])}


def make_key(account: str, region: str, kind: str, role: str, ident: str) -> str:
    return f"{account}|{region}|{kind}|{role}|{ident}"


def norm_host(h: str | None) -> str:
    return (h or "").strip().rstrip(".").lower()


EXCLUDED_ENGINES = ("redis", "valkey", "tair", "memcached")


def is_excluded_engine(engine: str | None) -> bool:
    e = (engine or "").lower()
    return any(x in e for x in EXCLUDED_ENGINES)


ENGINE_HINTS = [
    ("mariadb", "mariadb"), ("maria", "mariadb"), ("mysql", "mysql"), ("postgres", "postgresql"),
    ("pgsql", "postgresql"), ("mongo", "mongodb"), ("oracle", "oracle"), ("mssql", "sqlserver"),
    ("sqlserver", "sqlserver"), ("redis", "redis"),  # redis: 알아보고 EXCLUDED_ENGINES 로 제외하기 위한 힌트
    ("cassandra", "cassandra"), ("elastic", "elasticsearch"),
]


def guess_engine(name: str) -> str:
    n = (name or "").lower()
    for hint, engine in ENGINE_HINTS:
        if hint in n:
            return engine
    return "unknown"


def glob_any(value: str, patterns) -> bool:
    v = (value or "").lower()
    return any(fnmatch.fnmatchcase(v, str(p).lower()) for p in patterns or [])


def server_db_match(tags: dict, conf: dict) -> str | None:
    """서버(EC2 · ECS) 태그로 DB 서버 여부 판단 (대소문자 무시, * 와일드카드). 매칭 사유를 반환, 아니면 None.

    - name_patterns          : Name 태그 패턴
    - tags                   : {태그키: [값 패턴]}  (키에 * 를 쓰면 아무 태그)
    - exclude_name_patterns  : 위에서 매칭돼도 Name 이 이 패턴이면 제외
    """
    name = tags.get("Name", "")
    if glob_any(name, conf.get("exclude_name_patterns")):
        return None
    if glob_any(name, conf.get("name_patterns")):
        return f"Name={name}"
    for key, pats in (conf.get("tags") or {}).items():
        for k, v in tags.items():
            if fnmatch.fnmatchcase(k.lower(), str(key).lower()) and glob_any(v.strip(), pats):
                return f"{k}={v}"
    return None
