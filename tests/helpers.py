"""테스트용 DB 행 · 스냅샷 만들기."""
from dbaradar.common import make_key


def db(kind="RDS", ident="db1", account="aws-main", region="ap-northeast-2", **kw):
    role = kw.pop("role", "instance")
    row = {
        "key": make_key(account, region, kind, role, ident), "account": account, "region": region, "kind": kind,
        "role": role, "id": ident, "label": kw.pop("label", ident), "name": ident, "engine": "mysql",
        "engine_version": "8.0.35", "status": "available", "cluster_id": None, "domains": [], "elb": [],
        "log_exports": [], "log_groups": [], "security_groups": [], "tags": {}, "subs": None, "public": False,
        "encrypted": True, "deletion_protection": True, "backup_retention": 7, "auto_minor_upgrade": True,
        "port": "3306", "private_ip": "10.0.0.10", "vpc_id": "vpc-1",
    }
    row.update(kw)
    return row


def snap(dbs, **kw):
    out = {"dbs": dbs, "db_by_key": {d["key"]: d for d in dbs}, "logs": [], "records": [], "dms": [], "events": [],
           "errors": [], "scopes": []}
    out.update(kw)
    return out


# ---------------------------------------------------------------- 알림 설정 (사용자가 만든 알림)
def data_alert(topic, aid=None, dest=("dba",), **kw):
    return {"id": aid or topic, "name": kw.pop("name", topic), "enabled": kw.pop("enabled", True), "source": "data",
            "topic": topic, "destinations": list(dest), **kw}


def metric_alert(metric, threshold, aid=None, dest=("dba",), **kw):
    return {"id": aid or f"{metric}{threshold}", "name": kw.pop("name", f"{metric} {threshold}"),
            "enabled": kw.pop("enabled", True), "source": "metric", "metric": metric, "op": kw.pop("op", ">="),
            "threshold": threshold, "minutes": kw.pop("minutes", 10), "destinations": list(dest), **kw}


def notify_conf(*alerts, routes=("dba",), env="TEST_HOOK", **kw):
    return {"slack": [{"name": r, "webhook_env": env} for r in routes], "alerts": list(alerts), **kw}
