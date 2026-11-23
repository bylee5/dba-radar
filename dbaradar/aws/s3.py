"""S3 버킷 (읽기 전용).

버킷 목록은 계정당 1회(글로벌), 버킷별 설정은 버킷 리전 클라이언트로 병렬 조회.
크기 · 객체 수는 CloudWatch 일간 지표(AWS/S3 BucketSizeBytes, NumberOfObjects).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from botocore.exceptions import ClientError

from ..common import tags_to_dict
from .guard import guarded, is_denied
from .session import AccountSession, paginate


_S3_MISSING = ("NoSuchPublicAccessBlockConfiguration", "NoSuchBucketPolicy", "NoSuchLifecycleConfiguration",
               "ReplicationConfigurationNotFoundError", "NoSuchTagSet", "ServerSideEncryptionConfigurationNotFoundError",
               "NoSuchConfiguration", "ObjectLockConfigurationNotFoundError")


def _s3call(fn, missing=None):
    """(값, 상태) — 상태: ok / none(설정 없음) / denied / error"""
    try:
        return fn(), "ok"
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code in _S3_MISSING:
            return missing, "none"
        if is_denied(e) or code == "AccessDenied":
            return None, "denied"
        return None, "error"


def _bucket_detail(acct: AccountSession, b: dict) -> dict:
    name = b["Name"]
    region = b.get("BucketRegion")
    if not region:
        loc, st = _s3call(lambda: acct.client("s3", "us-east-1").get_bucket_location(Bucket=name))
        region = ((loc or {}).get("LocationConstraint") or "us-east-1") if st == "ok" else "us-east-1"
        region = {"EU": "eu-west-1"}.get(region, region)
    s3 = acct.client("s3", region)
    denied: list[str] = []

    def call(label, fn, missing=None):
        v, st = _s3call(fn, missing)
        if st == "denied":
            denied.append(label)
        return v, st

    enc, enc_st = call("암호화", lambda: s3.get_bucket_encryption(Bucket=name)["ServerSideEncryptionConfiguration"])
    rule = ((enc or {}).get("Rules") or [{}])[0]
    sse = rule.get("ApplyServerSideEncryptionByDefault") or {}
    ver, _ = call("버전 관리", lambda: s3.get_bucket_versioning(Bucket=name))
    pab, pab_st = call("퍼블릭 액세스 차단", lambda: s3.get_public_access_block(Bucket=name)["PublicAccessBlockConfiguration"], {})
    pol, pol_st = call("정책 상태", lambda: s3.get_bucket_policy_status(Bucket=name)["PolicyStatus"], {"IsPublic": False})
    lc, lc_st = call("수명 주기", lambda: s3.get_bucket_lifecycle_configuration(Bucket=name)["Rules"], [])
    logging_, _ = call("액세스 로그", lambda: s3.get_bucket_logging(Bucket=name).get("LoggingEnabled"))
    rep, rep_st = call("복제", lambda: s3.get_bucket_replication(Bucket=name)["ReplicationConfiguration"]["Rules"], [])
    tags, _ = call("태그", lambda: s3.get_bucket_tagging(Bucket=name)["TagSet"], [])
    lock, _ = call("객체 잠금", lambda: s3.get_object_lock_configuration(Bucket=name)["ObjectLockConfiguration"], {})

    lc = lc or []
    lc_actions = set()
    for r in lc:
        if r.get("Status") != "Enabled":
            continue
        if r.get("Transitions") or r.get("Transition"):
            lc_actions.add("전환")
        if r.get("Expiration"):
            lc_actions.add("만료")
        if r.get("NoncurrentVersionExpiration") or r.get("NoncurrentVersionTransitions"):
            lc_actions.add("이전 버전")
        if r.get("AbortIncompleteMultipartUpload"):
            lc_actions.add("미완료 업로드 정리")
    pab_all = bool(pab) and all(pab.get(k) for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy",
                                                     "RestrictPublicBuckets"))
    return {
        "account": acct.name, "region": region, "name": name, "created": b.get("CreationDate"),
        "arn": f"arn:aws:s3:::{name}",
        "encryption": sse.get("SSEAlgorithm") if enc_st == "ok" else ("없음" if enc_st == "none" else None),
        "kms_key": (sse.get("KMSMasterKeyID") or "").rsplit("/", 1)[-1], "bucket_key": rule.get("BucketKeyEnabled"),
        "versioning": (ver or {}).get("Status") or ("Disabled" if ver is not None else None),
        "mfa_delete": (ver or {}).get("MFADelete") == "Enabled",
        "pab_bucket": pab_all if pab_st in ("ok", "none") else None,
        "pab_detail": pab or {},
        "policy_public": (pol or {}).get("IsPublic") if pol_st in ("ok", "none") else None,
        "lifecycle_rules": len([r for r in lc if r.get("Status") == "Enabled"]) if lc_st in ("ok", "none") else None,
        "lifecycle_actions": sorted(lc_actions),
        "logging": (logging_ or {}).get("TargetBucket", ""),
        "replication_rules": len(rep or []) if rep_st in ("ok", "none") else None,
        "replication_targets": sorted({(r.get("Destination") or {}).get("Bucket", "").rsplit(":", 1)[-1] for r in rep or []} - {""}),
        "object_lock": (lock or {}).get("ObjectLockEnabled") == "Enabled",
        "tags": tags_to_dict(tags or []), "denied": denied,
        "size_bytes": None, "objects": None, "size_by_class": {},
    }


def _s3_sizes(acct: AccountSession, region: str, names: set[str]) -> dict:
    """CloudWatch AWS/S3 일간 지표 → {bucket: {"bytes": 합계, "objects": n, "by_class": {...}}}"""
    cw = acct.client("cloudwatch", region)
    mets = [m for m in paginate(cw, "list_metrics", "Metrics", Namespace="AWS/S3", MetricName="BucketSizeBytes")
            + paginate(cw, "list_metrics", "Metrics", Namespace="AWS/S3", MetricName="NumberOfObjects")]
    mets = [m for m in mets if {d["Name"]: d["Value"] for d in m["Dimensions"]}.get("BucketName") in names]
    out: dict = {}
    now = datetime.now(timezone.utc)
    for n in range(0, len(mets), 500):
        batch = mets[n:n + 500]
        qs = [{"Id": f"m{i}", "MetricStat": {"Metric": {"Namespace": "AWS/S3", "MetricName": m["MetricName"],
                                                        "Dimensions": m["Dimensions"]},
                                             "Period": 86400, "Stat": "Average"}} for i, m in enumerate(batch)]
        res = cw.get_metric_data(MetricDataQueries=qs, StartTime=now - timedelta(days=3), EndTime=now)["MetricDataResults"]
        for r in res:
            m = batch[int(r["Id"][1:])]
            if not r.get("Values"):
                continue
            latest = r["Values"][max(range(len(r["Values"])), key=lambda i: r["Timestamps"][i])]
            dims = {d["Name"]: d["Value"] for d in m["Dimensions"]}
            o = out.setdefault(dims["BucketName"], {"bytes": 0, "objects": None, "by_class": {}})
            if m["MetricName"] == "BucketSizeBytes":
                o["bytes"] += latest
                o["by_class"][dims.get("StorageType", "")] = latest
            else:
                o["objects"] = int(latest)
    return out


def collect_s3(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """계정의 S3 버킷 전체 (글로벌 1회 호출). region 인자는 무시."""
    s3 = acct.client("s3", "us-east-1")
    buckets = guarded(acct, "s3:ListAllMyBuckets", lambda: paginate(s3, "list_buckets", "Buckets"))
    if not buckets:
        return []
    acct_pab = None
    try:
        if acct.account_id:
            c = acct.client("s3control", "us-east-1").get_public_access_block(AccountId=acct.account_id)
            acct_pab = all(c["PublicAccessBlockConfiguration"].get(k) for k in
                           ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"))
    except ClientError as e:
        acct_pab = False if e.response.get("Error", {}).get("Code") == "NoSuchPublicAccessBlockConfiguration" else None
    except Exception:  # noqa: BLE001
        acct_pab = None
    with ThreadPoolExecutor(max_workers=16) as ex:
        rows = list(ex.map(lambda b: _bucket_detail(acct, b), buckets))
    by_region: dict[str, set] = {}
    for r in rows:
        by_region.setdefault(r["region"], set()).add(r["name"])
        r["pab_account"] = acct_pab
    sizes: dict = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(_s3_sizes, acct, rg, names) for rg, names in by_region.items()]
        for f in futs:
            try:
                sizes.update(f.result())
            except Exception:  # noqa: BLE001 - 지표 권한이 없으면 크기만 비움
                pass
    for r in rows:
        s = sizes.get(r["name"])
        if s:
            r["size_bytes"], r["objects"], r["size_by_class"] = s["bytes"], s["objects"], s["by_class"]
        # 퍼블릭 판단: 계정 또는 버킷 단위 차단이 모두 켜져 있으면 안전, 정책이 공개면 공개
        blocked = r["pab_account"] or r["pab_bucket"]
        r["public"] = "public" if r["policy_public"] else ("blocked" if blocked else
                                                           ("unknown" if blocked is None or r["pab_bucket"] is None else "open"))
    return rows
