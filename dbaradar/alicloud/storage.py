"""알리바바 OSS(버킷) · Function Compute 3.0(함수) — AWS S3 · Lambda 화면과 같은 행 형식.

OSS : ListBuckets(글로벌, 계정당 1회) + 버킷별 GetBucketInfo(ACL · 암호화 · 버전 관리) · GetBucketStat(용량 · 객체 수)
      · 퍼블릭 액세스 차단 · 정책 공개 여부 · 수명 주기. 서명 v1 (client.oss).
FC  : ListFunctions (리전별, ROA · ACS3 서명, client.roa). 환경변수 값은 저장하지 않고 호스트명만 뽑는다 (Lambda 와 같음).
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

from ..aws.lambdas import env_hosts
from .base import par, region_safe
from .client import CLOUD, FC_VERSION, AliAccount, AliError, parse_time

# FC 의 지원 종료 · 종료 임박 런타임 (알리바바 런타임 지원 정책)
FC_DEPRECATED = {"python2.7", "python3", "nodejs4.4", "nodejs6", "nodejs8", "nodejs10", "nodejs12", "dotnetcore2.1", "php7.2"}
FC_ENDING = {"nodejs14", "python3.9", "java8"}


def _x(root, path, default=None):
    v = root.find(path) if root is not None else None
    return v.text if v is not None and v.text is not None else default


def _try(fn, missing=None):
    """(값, 상태) — ok / none(설정 없음) / denied / error  (S3 화면의 상태와 같음)."""
    try:
        return fn(), "ok"
    except AliError as e:
        if e.status == 404 or e.code.startswith("NoSuch"):
            return missing, "none"
        if e.denied:
            return None, "denied"
        return None, "error"


# --------------------------------------------------------------------------- OSS
def collect_oss(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    buckets, marker = [], ""
    for _ in range(100):
        q = "?max-keys=1000" + (f"&marker={marker}" if marker else "")
        root = ET.fromstring(acct.oss("GET", "oss-cn-hangzhou.aliyuncs.com", "/", q))
        for b in root.iter("Bucket"):
            buckets.append({"name": _x(b, "Name"), "location": _x(b, "Location") or _x(b, "Region") or "",
                            "created": parse_time(_x(b, "CreationDate")), "storage_class": _x(b, "StorageClass")})
        if (_x(root, "IsTruncated") or "false").lower() != "true":
            break
        marker = _x(root, "NextMarker") or ""
        if not marker:
            break

    def one(b):
        name, loc = b["name"], b["location"] or "oss-cn-hangzhou"
        host = f"{name}.{loc}.aliyuncs.com"
        denied: list[str] = []

        def get(sub, label, missing=None):
            v, st = _try(lambda: ET.fromstring(acct.oss("GET", host, f"/{name}/?{sub}", f"?{sub}")), missing)
            if st == "denied":
                denied.append(label)
            return v, st
        info, _ = get("bucketInfo", "버킷 정보")
        bi = info.find("Bucket") if info is not None else None
        acl = _x(bi, "AccessControlList/Grant", "")
        sse = _x(bi, "ServerSideEncryptionRule/SSEAlgorithm")
        stat, _ = get("stat", "용량")
        pab, pab_st = get("publicAccessBlock", "퍼블릭 액세스 차단")
        pol, pol_st = get("policyStatus", "정책 상태")
        lc, lc_st = get("lifecycle", "수명 주기")
        blocked = (_x(pab, "BlockPublicAccess", "false") or "").lower() == "true" if pab is not None else (False if pab_st == "none" else None)
        policy_public = ((_x(pol, "IsPublic", "false") or "").lower() == "true") if pol is not None else (False if pol_st == "none" else None)
        acl_public = acl in ("public-read", "public-read-write")
        rules = [r for r in (lc.iter("Rule") if lc is not None else []) if (_x(r, "Status") or "") == "Enabled"]
        acts = sorted({a for r in rules for a, tag in (("전환", "Transition"), ("만료", "Expiration"),
                                                       ("이전 버전", "NoncurrentVersionExpiration"),
                                                       ("미완료 업로드 정리", "AbortMultipartUpload")) if r.find(tag) is not None})
        if acl_public or policy_public:
            public = "public"
        elif blocked:
            public = "blocked"
        elif blocked is None or policy_public is None:
            public = "unknown"
        else:
            public = "open"
        size = _x(stat, "Storage")
        objs = _x(stat, "ObjectCount")
        return {"account": acct.name, "region": loc.removeprefix("oss-"), "cloud": CLOUD, "name": name, "created": b["created"],
                "arn": f"acs:oss:*:*:{name}", "encryption": (None if bi is None else ("없음" if not sse or sse == "None" else sse)),
                "kms_key": _x(bi, "ServerSideEncryptionRule/KMSMasterKeyID", "") or "", "bucket_key": None,
                "versioning": _x(bi, "Versioning") or ("Disabled" if bi is not None else None), "mfa_delete": False,
                "pab_bucket": blocked, "pab_detail": {}, "pab_account": None, "policy_public": policy_public,
                "acl": acl, "lifecycle_rules": len(rules) if lc_st in ("ok", "none") else None, "lifecycle_actions": acts,
                "logging": _x(bi, "BucketPolicy/LogBucket", "") or "", "replication_rules": None, "replication_targets": [],
                "object_lock": False, "tags": {}, "denied": denied, "public": public,
                "size_bytes": int(size) if size and size.isdigit() else None, "objects": int(objs) if objs and objs.isdigit() else None,
                "size_by_class": {}, "storage_class": b.get("storage_class")}
    return par(one, [b for b in buckets if b["name"]], workers=8)


# --------------------------------------------------------------------------- Function Compute 3.0
def runtime_status(rt: str | None) -> str:
    if not rt:
        return "image"
    r = rt.lower()
    if r in ("custom", "custom.debian10", "custom-container"):
        return "image" if "container" in r else "ok"
    return "deprecated" if r in FC_DEPRECATED else ("ending" if r in FC_ENDING else "ok")


@region_safe
def collect_fc(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    aid = acct.caller_account_id()
    host = f"{aid}.{region}.fc.aliyuncs.com"
    fns, token = [], None
    for _ in range(100):
        q = {"limit": "100", **({"nextToken": token} if token else {})}
        try:
            r = acct.roa("GET", host, f"/{FC_VERSION}/functions", "ListFunctions", FC_VERSION, q)
        except AliError as e:
            if e.code in ("Endpoint.NotFound",) or e.status == 404:
                return []
            raise
        fns += r.get("functions") or []
        token = r.get("nextToken")
        if not token:
            break
    rows = []
    for f in fns:
        name = f.get("functionName") or ""
        env = f.get("environmentVariables") or {}
        vpc = f.get("vpcConfig") or {}
        log = f.get("logConfig") or {}
        rt = f.get("runtime")
        sgs = [vpc["securityGroupId"]] if vpc.get("securityGroupId") else []
        rows.append({
            "account": acct.name, "region": region, "cloud": CLOUD, "name": name,
            "arn": f.get("functionArn") or f"acs:fc:{region}:{aid}:functions/{name}",
            "runtime": rt or "컨테이너 이미지", "runtime_status": runtime_status(rt), "arch": "x86_64",
            "memory": f.get("memorySize"), "timeout": f.get("timeout"), "ephemeral": f.get("diskSize"),
            "code_size": f.get("codeSize"), "handler": f.get("handler", ""),
            "last_modified": parse_time(f.get("lastModifiedTime")), "description": f.get("description", ""),
            "role": (f.get("role") or "").rsplit("/", 1)[-1], "vpc_id": vpc.get("vpcId") or "",
            "subnets": vpc.get("vSwitchIds") or [], "security_groups": sgs, "layers": f.get("layers") or [],
            "env_keys": sorted(env), "env_hosts": env_hosts(env),          # 환경변수 값은 저장하지 않음
            "tracing": "", "dlq": False, "kms": False,
            "log_group": f'{log.get("project")}/{log.get("logstore")}' if log.get("project") else "",
            "log_retention": None, "log_exists": bool(log.get("project")), "log_bytes": 0, "log_sls": True,
            "metrics_at": None, "invocations": None, "errors": None, "throttles": None, "max_duration_ms": None,
        })
    return rows
