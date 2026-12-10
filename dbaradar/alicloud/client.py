"""알리바바 클라우드 API 클라이언트.

SDK 없이 표준 라이브러리로 RPC API(서명 v1, HMAC-SHA1)를 호출한다. 모든 호출은 조회(Describe*) 전용.

자격증명: 출발점(credential_source) → (선택) 중간 Role → 대상 Role 순으로 STS AssumeRole.
  credential_source
    ecs_ram_role : 알리바바 ECS 인스턴스 RAM 역할 (메타데이터 서버, 보안 강화 모드 토큰 지원) — 키 없음
    oidc         : RRSA/OIDC 토큰 파일로 AssumeRoleWithOIDC (ACK 파드 등) — 키 없음
    profile      : aliyun CLI 설정 파일(~/.aliyun/config.json) 프로파일 (AK/StsToken/RamRoleArn/EcsRamRole/ChainableRamRoleArn)
    env          : 환경변수 ALIBABA_CLOUD_ACCESS_KEY_ID / _SECRET (/ ALIBABA_CLOUD_SECURITY_TOKEN)
  role_arn / via_role_arn : 대상 계정 RAM Role / 중간(허브) Role. role_name + account_id 로 ARN 을 만들 수도 있다.
config.yaml 의 alicloud.auth: 에 공통값을 두고 계정마다 다른 값만 accounts[] 에 적는다 (계정 값이 우선).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path


CLOUD = "ali"
KINDS = {"AliRDS": "ApsaraDB RDS", "PolarDB": "PolarDB", "AliMongo": "ApsaraDB MongoDB",
         "ECS": "ECS 설치형 DB"}
DB_DATASETS = ("ali_rds", "ali_polardb", "ali_mongo", "ali_ecs")
# DB 외 데이터셋 → 스냅샷의 어느 목록에 합칠지 (AWS 데이터셋과 같은 행 형식)
EXTRA_DATASETS = {"ali_maint": "maint", "ali_events": "events", "ali_dns": "route53", "ali_lb": "elb",
                  "ali_oss": "s3", "ali_fc": "lambda"}
DATASETS = DB_DATASETS + ("ali_dts",) + tuple(EXTRA_DATASETS)
GLOBAL_DATASETS = ("ali_dns", "ali_oss")   # 계정당 한 번 (리전 자리는 'global')

# 제품별 (엔드포인트 접두사, API 버전)
PRODUCTS = {
    "ecs": ("ecs", "2014-05-26"), "rds": ("rds", "2014-08-15"), "polardb": ("polardb", "2017-08-01"),
    "mongo": ("mongodb", "2015-12-01"), "dts": ("dts", "2020-01-01"),
    "vpc": ("vpc", "2016-04-28"), "sts": ("sts", "2015-04-01"),
    "pvtz": ("pvtz", "2018-01-01"),            # PrivateZone (내부 도메인, 글로벌)
    "slb": ("slb", "2014-05-15"),              # CLB (예전 SLB)
    "alb": ("alb", "2020-06-16"), "nlb": ("nlb", "2022-04-30"),
    "cms": ("metrics", "2019-01-01"),          # CloudMonitor (서버 상태: DescribeMetricLast)
}
FC_VERSION = "2023-03-30"                      # Function Compute 3.0 (ROA · ACS3 서명)
DENIED_CODES = ("Forbidden", "NoPermission", "InvalidAccessKeyId", "SignatureDoesNotMatch", "NotAuthorized",
                "InvalidSecurityToken", "Unauthorized", "AccessDenied")
# 이 리전에서 제품을 지원하지 않을 때 나오는 오류 → 오류가 아니라 '리소스 없음'으로 처리
UNSUPPORTED_CODES = ("InvalidRegionId", "UnsupportedRegion", "Region.NotSupported", "InvalidRegion",
                     "RegionId.NotSupported", "UnsupportedOperation", "InvalidParameter.RegionId",
                     "OperationDenied.Region", "Forbidden.Region")


class AliError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status = code, message, status
        self.api, self.account = "", ""   # 예: rds:DescribeBackupPolicy (AliAccount.call 에서 채움)

    @property
    def denied(self) -> bool:
        return any(self.code.startswith(c) for c in DENIED_CODES) or self.status == 403

    @property
    def unsupported(self) -> bool:
        return any(self.code.startswith(c) for c in UNSUPPORTED_CODES)


def _pct(s) -> str:
    return urllib.parse.quote(str(s), safe="~")


def _cli_config() -> dict:
    p = Path(os.environ.get("ALIBABA_CLOUD_CONFIG_FILE") or (Path.home() / ".aliyun" / "config.json"))
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


META = "http://100.100.100.200"
AUTH_KEYS = ("credential_source", "profile", "ram_role_name", "role_name", "via_role_arn", "external_id",
             "via_external_id", "session_name", "duration_seconds", "sts_endpoint", "oidc_provider_arn",
             "oidc_token_file", "metadata_hardened")


def _meta_get(path: str, timeout: float = 2, hardened: str = "auto") -> str:
    """ECS 메타데이터 조회. 보안 강화 모드(토큰)를 먼저 시도하고, auto 면 실패 시 일반 모드."""
    token = None
    if hardened in ("auto", "required", True):
        try:
            req = urllib.request.Request(f"{META}/latest/api/token", method="PUT",
                                         headers={"X-aliyun-ecs-metadata-token-ttl-seconds": "21600"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                token = r.read().decode()
        except Exception:  # noqa: BLE001
            if hardened in ("required", True):
                raise
    headers = {"X-aliyun-ecs-metadata-token": token} if token else {}
    with urllib.request.urlopen(urllib.request.Request(f"{META}{path}", headers=headers), timeout=timeout) as r:
        return r.read().decode("utf-8")


def merge_auth(account: dict, defaults: dict | None) -> dict:
    out = {k: v for k, v in (defaults or {}).items() if k in AUTH_KEYS and v not in (None, "")}
    out.update({k: v for k, v in account.items() if v is not None})
    return out


class AliAccount:
    """알리바바 계정 하나. AWS AccountSession 과 같은 역할."""

    def __init__(self, conf: dict, timeout: float = 15):
        self.conf = conf
        self.name = conf["name"]
        self.profile = conf.get("profile")
        self.fixed_regions = list(conf.get("regions") or [])
        self.timeout = timeout
        self._creds: dict | None = None
        self._lock = threading.Lock()
        self._hosts: dict = {}
        self.account_id = str(conf.get("account_id") or self._id_from_arn(self.role_arn) or "")

    @staticmethod
    def _id_from_arn(arn):
        parts = (arn or "").split(":")  # acs:ram::1234567890:role/name
        return parts[3] if len(parts) > 4 and parts[3].isdigit() else None

    @property
    def role_arn(self) -> str | None:
        if self.conf.get("role_arn"):
            return self.conf["role_arn"]
        if self.conf.get("role_name") and self.conf.get("account_id"):
            return f'acs:ram::{self.conf["account_id"]}:role/{self.conf["role_name"]}'
        return None

    @property
    def source(self) -> str:
        src = str(self.conf.get("credential_source") or "").lower().replace("-", "_")
        if src in ("ecs_ram_role", "ecsramrole", "instance", "ecs"):
            return "ecs_ram_role"
        if src in ("oidc", "rrsa", "profile", "env"):
            return "oidc" if src == "rrsa" else src
        return "profile" if self.profile else "env"

    def describe(self) -> str:
        src = {"ecs_ram_role": "ECS 인스턴스 RAM 역할", "oidc": "OIDC(RRSA)", "profile": f"프로파일 {self.profile}",
               "env": "환경변수"}[self.source]
        hops = [x for x in (self.conf.get("via_role_arn"), self.role_arn) if x]
        return " → ".join([src] + [f"AssumeRole {h.split('/')[-1]}" for h in hops])

    # ---- 자격증명
    def _load_profile(self) -> dict:
        if not self.profile:
            ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID")
            sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
            if not (ak and sk):
                raise AliError("NoCredentials", "profile 이 없고 ALIBABA_CLOUD_ACCESS_KEY_ID/SECRET 환경변수도 없음")
            return {"mode": "AK", "access_key_id": ak, "access_key_secret": sk,
                    "sts_token": os.environ.get("ALIBABA_CLOUD_SECURITY_TOKEN", "")}
        cfg = _cli_config()
        for p in cfg.get("profiles") or []:
            if p.get("name") == self.profile:
                return p
        raise AliError("NoProfile", f"~/.aliyun/config.json 에 프로파일 '{self.profile}' 이 없음")

    # ---- 출발점 자격증명
    def _ecs_role(self, role: str | None = None) -> dict:
        hard = self.conf.get("metadata_hardened", "auto")
        try:
            role = role or self.conf.get("ram_role_name") or _meta_get("/latest/meta-data/ram/security-credentials/", 2, hard).strip().splitlines()[0]
            r = json.loads(_meta_get(f"/latest/meta-data/ram/security-credentials/{role}", 2, hard))
        except Exception as e:  # noqa: BLE001
            raise AliError("NoInstanceRole", "ECS 인스턴스 RAM 역할 자격증명을 가져오지 못함 — 이 서버가 알리바바 ECS 인지, "
                                             f"인스턴스에 RAM 역할이 연결됐는지 확인 ({type(e).__name__}: {e})") from None
        if r.get("Code") not in (None, "Success"):
            raise AliError("NoInstanceRole", f"ECS 메타데이터 응답 오류: {r.get('Code')}")
        return {"ak": r["AccessKeyId"], "sk": r["AccessKeySecret"], "token": r["SecurityToken"],
                "expires": parse_time(r["Expiration"]).timestamp()}

    def _oidc(self) -> dict:
        arn = self.role_arn or os.environ.get("ALIBABA_CLOUD_ROLE_ARN")
        prov = self.conf.get("oidc_provider_arn") or os.environ.get("ALIBABA_CLOUD_OIDC_PROVIDER_ARN")
        path = self.conf.get("oidc_token_file") or os.environ.get("ALIBABA_CLOUD_OIDC_TOKEN_FILE")
        if not (arn and prov and path):
            raise AliError("NoOidc", "OIDC 사용 시 role_arn · oidc_provider_arn · oidc_token_file (또는 RRSA 환경변수) 필요")
        token = Path(path).read_text(encoding="utf-8").strip()
        q = {"RoleArn": arn, "OIDCProviderArn": prov, "OIDCToken": token,
             "RoleSessionName": self.conf.get("session_name") or "dbaradar",
             "DurationSeconds": int(self.conf.get("duration_seconds") or 3600)}
        # AssumeRoleWithOIDC 는 서명 없는 호출
        url = f"https://{self._sts_host()}/?" + urllib.parse.urlencode({"Action": "AssumeRoleWithOIDC", "Format": "JSON",
                                                                          "Version": "2015-04-01", **q})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="POST"), timeout=self.timeout) as resp:
                r = json.loads(resp.read().decode())["Credentials"]
        except urllib.error.HTTPError as e:
            body = json.loads(e.read().decode() or "{}")
            raise AliError(body.get("Code") or f"HTTP{e.code}", body.get("Message") or e.reason, e.code) from None
        return {"ak": r["AccessKeyId"], "sk": r["AccessKeySecret"], "token": r["SecurityToken"],
                "expires": parse_time(r["Expiration"]).timestamp(), "_assumed": True}

    def _from_profile(self) -> dict:
        p = self._load_profile()
        mode = p.get("mode") or "AK"
        if mode in ("AK", "StsToken"):
            return {"ak": p["access_key_id"], "sk": p["access_key_secret"], "token": p.get("sts_token") or "", "expires": None}
        if mode == "EcsRamRole":
            return self._ecs_role(p.get("ram_role_name"))
        if mode == "RamRoleArn":
            base = {"ak": p["access_key_id"], "sk": p["access_key_secret"], "token": p.get("sts_token") or "", "expires": None}
            return self._assume(base, p["ram_role_arn"], None, p.get("ram_session_name"), p.get("expired_seconds"))
        if mode == "ChainableRamRoleArn":
            src = AliAccount({"name": self.name, "profile": p.get("source_profile"), "credential_source": "profile"}, self.timeout)
            return self._assume(src._from_profile(), p["ram_role_arn"], None, p.get("ram_session_name"), p.get("expired_seconds"))
        raise AliError("UnsupportedMode", f"프로파일 mode '{mode}' 는 지원하지 않음 "
                                          "(AK/StsToken/RamRoleArn/EcsRamRole/ChainableRamRoleArn)")

    def _sts_host(self) -> str:
        return self.conf.get("sts_endpoint") or "sts.aliyuncs.com"

    def _assume(self, base: dict, arn: str, external_id: str | None, session: str | None = None, duration=None) -> dict:
        q = {"RoleArn": arn, "RoleSessionName": session or self.conf.get("session_name") or "dbaradar",
             "DurationSeconds": int(duration or self.conf.get("duration_seconds") or 3600)}
        if external_id:
            q["ExternalId"] = external_id
        try:
            r = _rpc(base, self._sts_host(), "2015-04-01", "AssumeRole", q, self.timeout)["Credentials"]
        except AliError as e:
            raise AliError(e.code, f"AssumeRole 실패 ({arn}): {e.message}", e.status) from None
        return {"ak": r["AccessKeyId"], "sk": r["AccessKeySecret"], "token": r["SecurityToken"],
                "expires": parse_time(r["Expiration"]).timestamp()}

    def creds(self) -> dict:
        with self._lock:
            c = self._creds
            if c and (not c.get("expires") or c["expires"] - time.time() > 300):
                return c
            src = self.source
            if src == "ecs_ram_role":
                c = self._ecs_role()
            elif src == "oidc":
                c = self._oidc()
            elif src == "profile":
                c = self._from_profile()
            else:
                c = self._load_profile()  # env (profile 없음)
                c = {"ak": c["access_key_id"], "sk": c["access_key_secret"], "token": c.get("sts_token") or "", "expires": None}
            if self.conf.get("via_role_arn"):
                c = self._assume(c, self.conf["via_role_arn"], self.conf.get("via_external_id"))
            if self.role_arn and not c.get("_assumed"):
                c = self._assume(c, self.role_arn, self.conf.get("external_id"))
            self._creds = c
            return c

    # ---- 호출
    def call(self, product: str, region: str | None, action: str, params: dict | None = None) -> dict:
        prefix, version = PRODUCTS[product]
        params = dict(params or {})
        if region and "RegionId" not in params:
            params["RegionId"] = region
        hosts = [f"{prefix}.{region}.aliyuncs.com", f"{prefix}.aliyuncs.com"] if region else [f"{prefix}.aliyuncs.com"]
        known = self._hosts.get((prefix, region))
        if known:
            hosts = [known]
        last: Exception | None = None
        for h in hosts:
            try:
                out = _rpc(self.creds(), h, version, action, params, self.timeout)
                self._hosts[(prefix, region)] = h
                return out
            except AliError as e:
                e.api, e.account = f"{product}:{action}", self.name
                raise
            except (socket.gaierror, urllib.error.URLError) as e:  # 지역 엔드포인트가 없으면 공용 엔드포인트로
                if isinstance(e, urllib.error.URLError) and not isinstance(getattr(e, "reason", None), socket.gaierror):
                    raise
                last = e
        raise AliError("Endpoint.NotFound", f"{prefix} 엔드포인트를 찾지 못함 ({region}): {last}")

    def pages(self, product: str, region: str, action: str, list_path: str, params: dict | None = None,
              page_size: int = 100) -> list[dict]:
        """PageNumber/PageSize 방식 목록 전체."""
        out: list[dict] = []
        page = 1
        while True:
            r = self.call(product, region, action, {**(params or {}), "PageNumber": page, "PageSize": page_size})
            items = dig(r, list_path) or []
            out += items
            total = int(r.get("TotalRecordCount") or r.get("TotalCount") or r.get("TotalRecordcount") or 0)
            if not items or len(items) < page_size or (total and len(out) >= total) or page > 200:
                return out
            page += 1

    def token_pages(self, product: str, region: str, action: str, list_key: str, params: dict | None = None,
                    page_size: int = 100) -> list[dict]:
        """NextToken/MaxResults 방식 목록 전체 (ALB · NLB)."""
        out: list[dict] = []
        token = None
        for _ in range(200):
            q = {**(params or {}), "MaxResults": page_size}
            if token:
                q["NextToken"] = token
            r = self.call(product, region, action, q)
            out += dig(r, list_key) or []
            token = r.get("NextToken")
            if not token:
                break
        return out

    def caller_account_id(self) -> str:
        if not self.account_id:
            self.account_id = str((self.call("sts", None, "GetCallerIdentity", {}) or {}).get("AccountId") or "")
        return self.account_id

    def oss(self, method: str, host: str, resource: str, query: str = "") -> bytes:
        """OSS REST 요청 (서명 v1). resource 예: '/' · '/<버킷>/?bucketInfo'. 반환: 응답 본문(XML)."""
        c = self.creds()
        date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        headers = {"Date": date}
        if c.get("token"):
            headers["x-oss-security-token"] = c["token"]
        headers["Authorization"] = oss_auth(c["ak"], c["sk"], method, date, resource,
                                            {k: v for k, v in headers.items() if k.startswith("x-oss-")})
        url = f"https://{host}/{query}"
        req = urllib.request.Request(url, method=method, headers={**headers, "User-Agent": "dbaradar/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            code, msg = _xml_error(e.read())
            raise AliError(code or f"HTTP{e.code}", msg or e.reason, e.code) from None

    def roa(self, method: str, host: str, path: str, action: str, version: str, query: dict | None = None) -> dict:
        """ROA 형식 API (Function Compute 3.0 등) — ACS3-HMAC-SHA256 서명."""
        c = self.creds()
        headers = acs3_headers(c, method, host, path, query or {}, action, version)
        qs = "&".join(f"{_pct(k)}={_pct(v)}" for k, v in sorted((query or {}).items()))
        req = urllib.request.Request(f"https://{host}{path}" + (f"?{qs}" if qs else ""), method=method,
                                     headers={**headers, "User-Agent": "dbaradar/1.0", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                body = {}
            raise AliError(body.get("Code") or body.get("code") or f"HTTP{e.code}",
                           body.get("Message") or body.get("message") or e.reason, e.code) from None

    def regions(self) -> list[str]:
        if self.fixed_regions:
            return self.fixed_regions
        r = self.call("ecs", None, "DescribeRegions", {"AcceptLanguage": "en-US"})
        return sorted(x["RegionId"] for x in dig(r, "Regions.Region") or [])


def _rpc(c: dict, host: str, version: str, action: str, params: dict, timeout: float) -> dict:
    q = {"Format": "JSON", "Version": version, "AccessKeyId": c["ak"], "SignatureMethod": "HMAC-SHA1",
         "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "SignatureVersion": "1.0",
         "SignatureNonce": uuid.uuid4().hex, "Action": action,
         **{k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items() if v is not None}}
    if c.get("token"):
        q["SecurityToken"] = c["token"]
    canon = "&".join(f"{_pct(k)}={_pct(v)}" for k, v in sorted(q.items()))
    sts = "GET&%2F&" + _pct(canon)
    sig = base64.b64encode(hmac.new((c["sk"] + "&").encode(), sts.encode(), hashlib.sha1).digest()).decode()
    url = f"https://{host}/?{canon}&Signature={_pct(sig)}"
    req = urllib.request.Request(url, headers={"User-Agent": "dbaradar/1.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = {}
        raise AliError(body.get("Code") or f"HTTP{e.code}", body.get("Message") or e.reason, e.code) from None


def oss_auth(ak: str, sk: str, method: str, date: str, resource: str, oss_headers: dict,
             content_md5: str = "", content_type: str = "") -> str:
    """OSS 서명 v1: VERB \n Content-MD5 \n Content-Type \n Date \n CanonicalizedOSSHeaders CanonicalizedResource."""
    canon_h = "".join(f"{k.lower()}:{str(v).strip()}\n" for k, v in sorted(oss_headers.items(), key=lambda x: x[0].lower()))
    sts = f"{method}\n{content_md5}\n{content_type}\n{date}\n{canon_h}{resource}"
    sig = base64.b64encode(hmac.new(sk.encode(), sts.encode(), hashlib.sha1).digest()).decode()
    return f"OSS {ak}:{sig}"


def acs3_headers(c: dict, method: str, host: str, path: str, query: dict, action: str, version: str,
                 body: bytes = b"", now: datetime | None = None, nonce: str | None = None) -> dict:
    """ACS3-HMAC-SHA256 서명 헤더 (ROA · RPC 공통 v3 서명)."""
    payload_hash = hashlib.sha256(body).hexdigest()
    h = {"host": host, "x-acs-action": action, "x-acs-version": version,
         "x-acs-date": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "x-acs-signature-nonce": nonce or uuid.uuid4().hex, "x-acs-content-sha256": payload_hash}
    if c.get("token"):
        h["x-acs-security-token"] = c["token"]
    signed = sorted(h)
    canon_q = "&".join(f"{_pct(k)}={_pct(v)}" for k, v in sorted(query.items()))
    canon = "\n".join([method, path, canon_q, "".join(f"{k}:{h[k]}\n" for k in signed), ";".join(signed), payload_hash])
    sts = "ACS3-HMAC-SHA256\n" + hashlib.sha256(canon.encode()).hexdigest()
    sig = hmac.new(c["sk"].encode(), sts.encode(), hashlib.sha256).hexdigest()
    h["Authorization"] = f"ACS3-HMAC-SHA256 Credential={c['ak']},SignedHeaders={';'.join(signed)},Signature={sig}"
    return h


def _xml_error(raw: bytes) -> tuple[str, str]:
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(raw)
        return (root.findtext("Code") or ""), (root.findtext("Message") or "")
    except Exception:  # noqa: BLE001
        return "", ""


def _http_get(url: str, timeout: float) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8")


def parse_time(s):
    if not s:
        return None
    s = str(s).replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%dT%H:%M%z"):
        try:
            d = datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def dig(obj, path: str):
    for p in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(p)
    return obj


def accounts(settings: dict) -> list[AliAccount]:
    conf = settings.get("alicloud") or {}
    timeout = float(conf.get("timeout_seconds", 15))
    return [AliAccount(merge_auth(a, conf.get("auth")), timeout) for a in conf.get("accounts") or [] if a.get("name")]
