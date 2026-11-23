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
