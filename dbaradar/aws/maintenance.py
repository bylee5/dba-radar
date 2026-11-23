"""RDS 유지관리 대기 작업 · 권장사항."""
from __future__ import annotations

from botocore.exceptions import ClientError

from .session import AccountSession, paginate


def collect_maintenance(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """RDS/Aurora/DocDB 대기 중인 유지관리 작업 + EC2 예정 이벤트(재부팅, 리타이어 등)."""
    rds = acct.client("rds", region)
    rows = []
    for x in paginate(rds, "describe_pending_maintenance_actions", "PendingMaintenanceActions"):
        arn = x["ResourceIdentifier"]
        for a in x.get("PendingMaintenanceActionDetails", []):
            rows.append({"account": acct.name, "region": region, "source": "RDS", "arn": arn,
                         "resource": arn.rsplit(":", 1)[-1], "resource_type": arn.split(":")[5],
                         "action": a.get("Action"), "description": a.get("Description", ""),
                         "current_apply": a.get("CurrentApplyDate"), "auto_applied_after": a.get("AutoAppliedAfterDate"),
                         "forced_apply": a.get("ForcedApplyDate"), "opt_in": a.get("OptInStatus", ""),
                         "db_key": None})
    ec2 = acct.client("ec2", region)
    for st in paginate(ec2, "describe_instance_status", "InstanceStatuses", IncludeAllInstances=True):
        for ev in st.get("Events", []):
            if (ev.get("Description") or "").startswith("[Completed]") or (ev.get("Description") or "").startswith("[Canceled]"):
                continue
            rows.append({"account": acct.name, "region": region, "source": "EC2", "arn": st["InstanceId"],
                         "resource": st["InstanceId"], "resource_type": "instance",
                         "action": ev.get("Code"), "description": ev.get("Description", ""),
                         "current_apply": ev.get("NotBefore"), "auto_applied_after": None,
                         "forced_apply": ev.get("NotAfter"), "opt_in": "", "db_key": None})
    return rows


def collect_recommendations(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """RDS 권장사항 (Aurora/RDS 대상, AWS 가 자동 분석)."""
    rds = acct.client("rds", region)
    rows = []
    try:
        recs = paginate(rds, "describe_db_recommendations", "DBRecommendations")
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "InvalidAction":  # 이 리전에서는 미지원
            return []
        raise
    for r in recs:
        actions = r.get("RecommendedActions") or []
        ctx = [(c["Key"], c["Value"]) for a in actions for c in a.get("ContextAttributes", []) or []]
        arn = r.get("ResourceArn", "")
        rows.append({"account": acct.name, "region": region, "id": r.get("RecommendationId"),
                     "type": (r.get("TypeId") or "").split("::")[-1], "type_id": r.get("TypeId"),
                     "category": r.get("Category", ""), "severity": r.get("Severity", ""), "status": r.get("Status", ""),
                     "detection": r.get("Detection", ""), "recommendation": r.get("Recommendation", ""),
                     "description": r.get("Description", ""), "impact": r.get("Impact", ""),
                     "arn": arn, "resource": arn.rsplit(":", 1)[-1] if arn else "",
                     "context": ctx, "links": [(l.get("Text", l.get("Url")), l.get("Url")) for l in r.get("Links", [])],
                     "created": r.get("CreatedTime"), "updated": r.get("UpdatedTime"), "db_key": None})
    return rows
