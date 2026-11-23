"""RDS · DMS 이벤트와 이벤트 구독(EventBridge 규칙 · SNS)."""
from __future__ import annotations

from botocore.exceptions import ClientError

from .guard import CachedDenied, guarded, is_denied
from .session import AccountSession, paginate


EVENT_DAYS = 14  # RDS / DMS 이벤트 API 의 최대 조회 기간


def collect_events(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """RDS·DocDB·Neptune 이벤트 + DMS 이벤트 (최근 14일).
    권한이 없는 서비스는 {'rtype': 'denied'} 행으로 알려준다 (오류 배너 대신 화면 안내)."""
    rows: list[dict] = []
    base = {"account": acct.name, "region": region}
    rds = acct.client("rds", region)
    for e in paginate(rds, "describe_events", "Events", Duration=EVENT_DAYS * 24 * 60):
        rows.append({**base, "rtype": "event", "service": "RDS", "source_type": e.get("SourceType", ""),
                     "source_id": e.get("SourceIdentifier", ""), "source_arn": e.get("SourceArn", ""),
                     "message": e.get("Message", ""), "categories": e.get("EventCategories", []),
                     "date": e.get("Date")})
    try:
        dms = acct.client("dms", region)
        for e in guarded(acct, "dms:DescribeEvents",
                         lambda: paginate(dms, "describe_events", "Events", Duration=EVENT_DAYS * 24 * 60)):
            rows.append({**base, "rtype": "event", "service": "DMS", "source_type": e.get("SourceType", ""),
                         "source_id": e.get("SourceIdentifier", ""), "source_arn": "",
                         "message": e.get("Message", ""), "categories": e.get("EventCategories", []),
                         "date": e.get("Date")})
    except (ClientError, CachedDenied) as e:
        if isinstance(e, ClientError) and not is_denied(e):
            raise
        rows.append({**base, "rtype": "denied", "service": "DMS", "what": "이벤트", "action": "dms:DescribeEvents"})
    return rows


def mask_endpoint(ep: str) -> str:
    """SNS 수신처 표시용: URL 의 쿼리 값(API 키 등)과 사용자 정보를 가린다."""
    if not ep.lower().startswith(("http://", "https://")):
        return ep
    from urllib.parse import urlsplit, urlunsplit, parse_qsl
    u = urlsplit(ep)
    netloc = u.hostname or ""
    if u.port:
        netloc += f":{u.port}"
    query = "&".join(f"{k}=****" for k, _ in parse_qsl(u.query, keep_blank_values=True))
    return urlunsplit((u.scheme, netloc, u.path, query, ""))


def collect_event_subs(acct: AccountSession, region: str, settings: dict) -> list[dict]:
    """이벤트 구독: RDS·DocDB·Neptune(같은 API), DMS, 그리고 EC2·RDS·DMS 대상 EventBridge 규칙."""
    rows: list[dict] = []
    base = {"account": acct.name, "region": region}
    topics: set[str] = set()

    def sub_row(service, s, id_key, src_key):
        topics.add(s.get("SnsTopicArn", ""))
        return {**base, "rtype": "sub", "service": service, "id": s.get(id_key, ""),
                "source_type": s.get(src_key) or "(전체)", "source_ids": s.get("SourceIdsList") or [],
                "categories": s.get("EventCategoriesList") or [], "enabled": s.get("Enabled"),
                "status": s.get("Status", ""), "topic": s.get("SnsTopicArn", ""),
                "created": s.get("SubscriptionCreationTime", ""), "targets": []}

    rds = acct.client("rds", region)
    for s in paginate(rds, "describe_event_subscriptions", "EventSubscriptionsList"):
        rows.append(sub_row("RDS", s, "CustSubscriptionId", "SourceType"))
    try:
        dms = acct.client("dms", region)
        for s in guarded(acct, "dms:DescribeEventSubscriptions",
                         lambda: paginate(dms, "describe_event_subscriptions", "EventSubscriptionsList")):
            rows.append(sub_row("DMS", s, "CustSubscriptionId", "SourceType"))
    except (ClientError, CachedDenied) as e:
        if isinstance(e, ClientError) and not is_denied(e):
            raise
        rows.append({**base, "rtype": "denied", "service": "DMS", "what": "이벤트 구독",
                     "action": "dms:DescribeEventSubscriptions"})
    # EventBridge: EC2 는 이벤트 구독 기능이 없어 EventBridge 규칙으로 알림을 받는다
    try:
        eb = acct.client("events", region)
        for r in guarded(acct, "events:ListRules", lambda: paginate(eb, "list_rules", "Rules")):
            pat = r.get("EventPattern") or ""
            svcs = [n for n, key in (("EC2", '"aws.ec2"'), ("RDS", '"aws.rds"'), ("DMS", '"aws.dms"'),
                                     ("DocDB", '"aws.docdb"'), ("Health", '"aws.health"')) if key in pat]
            if not svcs:
                continue
            targets = [t.get("Arn", "") for t in paginate(eb, "list_targets_by_rule", "Targets", Rule=r["Name"],
                                                          EventBusName=r.get("EventBusName", "default"))]
            topics.update(t for t in targets if ":sns:" in t)
            rows.append({**base, "rtype": "rule", "service": "/".join(svcs), "id": r["Name"],
                         "source_type": "EventBridge 규칙", "source_ids": [], "categories": [],
                         "enabled": r.get("State") == "ENABLED", "status": r.get("State", ""),
                         "topic": "", "pattern": pat, "created": "", "targets": targets,
                         "description": r.get("Description", "")})
    except (ClientError, CachedDenied) as e:
        if isinstance(e, ClientError) and not is_denied(e):
            raise
        rows.append({**base, "rtype": "denied", "service": "EC2 (EventBridge)", "what": "EventBridge 규칙",
                     "action": "events:ListRules, events:ListTargetsByRule"})
    # 알림을 실제로 받는 곳 (SNS 구독)
    if topics - {""}:
        sns = acct.client("sns", region)
        for t in sorted(topics - {""}):
            try:
                subs = paginate(sns, "list_subscriptions_by_topic", "Subscriptions", TopicArn=t)
            except ClientError:
                continue
            rows.append({**base, "rtype": "topic", "topic": t,
                         "receivers": [f'{x.get("Protocol")}: {mask_endpoint(x.get("Endpoint", ""))}' for x in subs]})
    return rows
