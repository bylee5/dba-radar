"""AWS 계정별 세션 관리.

자격증명 출발점(credential_source) → (선택) 중간 Role → 대상 계정 Role 순으로 AssumeRole 한다.

  credential_source
    instance : EC2 인스턴스 역할(IMDS) / ECS·EKS 컨테이너 역할만 사용. 서버에 키 파일·환경변수가 있어도 무시
    profile  : ~/.aws/config 프로파일 (source_profile 또는 profile) — 개발 PC 테스트용
    default  : boto3 기본 체인 (환경변수 → 키 파일 → … → 인스턴스 역할)
  role_arn         : 대상 계정 Role (생략하면 출발점 자격증명을 그대로 사용)
  via_role_arn     : 대상 Role 앞에 거쳐 갈 중간(허브) Role — Role 체이닝
  role_name        : role_arn 대신 이름만 주면 arn:aws:iam::{account_id}:role/{role_name} 으로 만든다

config.yaml 의 aws_auth: 에 공통값을 두고, 계정마다 다른 값만 accounts[] 에 적는다 (계정 값이 우선).
"""
from __future__ import annotations

import os
import threading
import time

import boto3
import botocore.session
from botocore.config import Config
from botocore.exceptions import NoCredentialsError


BOTO_CFG = Config(
    retries={"max_attempts": 6, "mode": "adaptive"},
    connect_timeout=5,
    read_timeout=30,
    user_agent_extra="dba-radar",
)

# aws_auth: 에서 계정 설정으로 상속되는 키
AUTH_KEYS = ("credential_source", "source_profile", "role_name", "via_role_arn", "external_id", "via_external_id",
             "session_name", "duration_seconds", "sts_region")
INSTANCE_METHODS = ("iam-role", "container-role")


class CredentialError(Exception):
    """자격증명을 얻지 못함 (원인을 사람이 읽을 수 있게)."""


def merge_auth(account: dict, defaults: dict | None) -> dict:
    """aws_auth 공통값 + 계정 값 (계정 값 우선)."""
    out = {k: v for k, v in (defaults or {}).items() if k in AUTH_KEYS and v not in (None, "")}
    out.update({k: v for k, v in account.items() if v is not None})
    return out


def instance_session() -> boto3.Session:
    """EC2 인스턴스 프로파일(IMDSv2) / 컨테이너 역할만 쓰는 세션. 환경변수·키 파일·SSO 는 보지 않는다."""
    bs = botocore.session.get_session()
    resolver = bs.get_component("credential_provider")
    resolver.providers = [p for p in resolver.providers if getattr(p, "METHOD", "") in INSTANCE_METHODS]
    return boto3.Session(botocore_session=bs)


class AccountSession:
    """설정 파일의 계정 1개에 대한 세션. 스레드 안전하게 client 를 생성한다."""

    def __init__(self, cfg: dict, default_regions: list[str], exclude_regions: list[str] | None = None):
        self.cfg = cfg
        self._exclude_regions = exclude_regions or []
        self.name: str = cfg["name"]
        self._default_regions = default_regions
        self._lock = threading.Lock()
        self._session: boto3.Session | None = None
        self._expires = 0.0
        self._account_id: str | None = cfg.get("account_id") or self._id_from_arn(self.role_arn)
        self._regions: list[str] | None = None

    # ------------------------------------------------------------------ 설정 해석
    @staticmethod
    def _id_from_arn(arn: str | None) -> str | None:
        parts = (arn or "").split(":")
        return parts[4] if len(parts) > 5 and parts[4].isdigit() else None

    @property
    def role_arn(self) -> str | None:
        if self.cfg.get("role_arn"):
            return self.cfg["role_arn"]
        if self.cfg.get("role_name") and self.cfg.get("account_id"):
            return f'arn:aws:iam::{self.cfg["account_id"]}:role/{self.cfg["role_name"]}'
        return None

    @property
    def source(self) -> str:
        src = (self.cfg.get("credential_source") or "").lower()
        if src in ("instance", "ec2", "ec2instancemetadata", "ecscontainer", "container"):
            return "instance"
        if src in ("profile", "default"):
            return src
        # 지정이 없으면: profile/source_profile 이 있으면 프로파일, 아니면 기본 체인
        return "profile" if (self.cfg.get("profile") or self.cfg.get("source_profile")) else "default"

    def describe(self) -> str:
        """화면·로그용 인증 경로 설명 (비밀값 없음)."""
        src = {"instance": "EC2 인스턴스 역할", "profile": f'프로파일 {self.cfg.get("source_profile") or self.cfg.get("profile")}',
               "default": "기본 자격증명 체인"}[self.source]
        hops = [x for x in (self.cfg.get("via_role_arn"), self.role_arn) if x]
        return " → ".join([src] + [f"AssumeRole {h.split('/')[-1]}" for h in hops])

    # ------------------------------------------------------------------ session
    def _base_session(self) -> boto3.Session:
        src = self.source
        if src == "instance":
            return instance_session()
        if src == "profile":
            profile = self.cfg.get("source_profile") if self.role_arn else (self.cfg.get("profile") or self.cfg.get("source_profile"))
            return boto3.Session(profile_name=profile)
        return boto3.Session()

    def _sts(self, sess: boto3.Session):
        region = self.cfg.get("sts_region") or os.environ.get("AWS_REGION") or (self._default_regions or ["ap-northeast-2"])[0]
        return sess.client("sts", region_name=region, config=BOTO_CFG)  # 리전 STS 엔드포인트 (VPC 엔드포인트 사용 가능)

    def _assume(self, sess: boto3.Session, arn: str, external_id: str | None) -> tuple[boto3.Session, float]:
        params = {"RoleArn": arn, "RoleSessionName": self.cfg.get("session_name", "dba-radar"),
                  "DurationSeconds": int(self.cfg.get("duration_seconds", 3600))}
        if external_id:
            params["ExternalId"] = external_id
        try:
            creds = self._sts(sess).assume_role(**params)["Credentials"]
        except NoCredentialsError:
            raise CredentialError(self._no_creds_text()) from None
        except Exception as e:  # noqa: BLE001
            if "DurationSeconds" in str(e) and params["DurationSeconds"] > 3600:  # Role 체이닝은 최대 1시간
                params["DurationSeconds"] = 3600
                creds = self._sts(sess).assume_role(**params)["Credentials"]
            else:
                raise CredentialError(f"AssumeRole 실패 ({arn}): {e}") from e
        return boto3.Session(aws_access_key_id=creds["AccessKeyId"], aws_secret_access_key=creds["SecretAccessKey"],
                             aws_session_token=creds["SessionToken"]), creds["Expiration"].timestamp()

    def _no_creds_text(self) -> str:
        if self.source == "instance":
            return ("EC2 인스턴스 역할 자격증명을 찾지 못함 — 인스턴스 프로파일(IAM Role) 연결과 IMDS 접근 "
                    "(IMDSv2 hop limit 2 이상, 컨테이너면 태스크 역할)을 확인")
        return "AWS 자격증명을 찾지 못함 — credential_source/profile 설정 확인"

    def _get_session(self) -> boto3.Session:
        # self._lock 을 잡은 상태에서 호출
        if self._session is not None and time.time() < self._expires - 300:
            return self._session
        sess, expires = self._base_session(), float("inf")
        if self.cfg.get("via_role_arn"):
            sess, expires = self._assume(sess, self.cfg["via_role_arn"], self.cfg.get("via_external_id"))
        if self.role_arn:
            sess, exp2 = self._assume(sess, self.role_arn, self.cfg.get("external_id"))
            expires = min(expires, exp2)
        elif sess.get_credentials() is None:
            raise CredentialError(self._no_creds_text())
        # 인스턴스 역할 자체(Role 없이)는 boto3 가 자동 갱신하므로 세션을 계속 써도 됨
        self._session, self._expires = sess, expires
        return sess

    def client(self, service: str, region: str):
        # boto3.Session 은 스레드 안전하지 않으므로 client 생성은 락 안에서 수행
        with self._lock:
            return self._get_session().client(service, region_name=region, config=BOTO_CFG)

    # ------------------------------------------------------------------ meta
    @property
    def account_id(self) -> str:
        if self._account_id is None:
            try:
                self._account_id = self.client("sts", "us-east-1").get_caller_identity()["Account"]
            except Exception:  # noqa: BLE001 - 표시용 정보이므로 실패해도 진행
                self._account_id = ""
        return self._account_id

    def regions(self) -> list[str]:
        if self._regions is not None:
            return self._regions
        regions = self.cfg.get("regions") or self._default_regions
        if regions == "all" or regions == ["all"]:
            ec2 = self.client("ec2", "us-east-1")
            resp = ec2.describe_regions(Filters=[{"Name": "opt-in-status", "Values": ["opt-in-not-required", "opted-in"]}])
            regions = sorted(r["RegionName"] for r in resp["Regions"])
        exclude = set(self.cfg.get("exclude_regions") or []) | set(self._exclude_regions)
        self._regions = [r for r in regions if r not in exclude]
        return self._regions


def paginate(client, op: str, key: str, **kwargs) -> list:
    """paginator 가 있으면 사용하고, 없으면 단일 호출."""
    if client.can_paginate(op):
        out: list = []
        for page in client.get_paginator(op).paginate(**kwargs):
            out.extend(page.get(key, []))
        return out
    return getattr(client, op)(**kwargs).get(key, [])
