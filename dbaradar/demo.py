"""데모 모드: AWS 자격증명 없이 화면을 확인하기 위한 가짜 AWS API 응답.

실제 수집 코드(dbaradar.aws)가 그대로 실행되도록 boto3 client 를 흉내낸다.
"""
from __future__ import annotations

import json
import random
import urllib.parse
from datetime import datetime, timedelta, timezone

NOW = datetime.now(timezone.utc)
T0 = NOW - timedelta(days=400)

DEMO_CONFIG = {
    "cache_ttl_seconds": 300,
    "default_regions": ["ap-northeast-2"],
    "accounts": [
        {"name": "prod", "account_id": "111111111111", "regions": ["ap-northeast-2", "ap-northeast-1"]},
        {"name": "stg", "account_id": "222222222222", "regions": ["ap-northeast-2"]},
        {"name": "shared-network", "account_id": "333333333333", "regions": ["ap-northeast-2"]},
    ],
    "ec2_db": {"tags": {"Role": ["db"]}, "engine_tag": "DBEngine", "port_tag": "DBPort",
               "log_group_prefixes": ["/ec2/db/"], "log_group_patterns": []},
    "route53": {"include_public_zones": False, "record_types": ["A", "AAAA", "CNAME"]},
    "logs": {"extra_prefixes": [], "include_dms": True},
    "people": {"slack": {"fields": {"ldap": "LDAP", "seat": "자리", "hire_date": "입사일", "leave_date": "퇴사일"}},
               "hr": {"active_url": "https://hr.example.com/v1/user/list/active",
                      "external_url": "https://hr.example.com/v1/user/list/external"}},
}


def _tags(d):
    return [{"Key": k, "Value": v} for k, v in d.items()]


def _rds_host(ident, kind, region, suffix="cabc12xyz"):
    prefix = {"cluster": f"{ident}.cluster-", "ro": f"{ident}.cluster-ro-", "inst": f"{ident}."}[kind]
    return f"{prefix}{suffix}.{region}.rds.amazonaws.com"


def _docdb_host(ident, kind, region):
    prefix = {"cluster": f"{ident}.cluster-", "ro": f"{ident}.cluster-ro-", "inst": f"{ident}."}[kind]
    return f"{prefix}cdef34uvw.{region}.docdb.amazonaws.com"


# ----------------------------------------------------------------------------- 데이터 정의

def _subnet_group(name, vpc, region):
    return {"DBSubnetGroupName": name, "VpcId": vpc,
            "Subnets": [{"SubnetIdentifier": f"subnet-0{i}a1b2c3d4", "SubnetAvailabilityZone": {"Name": f"{region}{z}"}}
                        for i, z in enumerate("ac")]}


def _instance(ident, engine, ver, cls, region, vpc, sg, cluster=None, multi_az=False, storage=None, logs=None,
              host=None, az="a"):
    d = {"DBInstanceIdentifier": ident, "DBInstanceArn": f"arn:aws:rds:{region}:000:db:{ident}",
         "Engine": engine, "EngineVersion": ver, "DBInstanceClass": cls, "DBInstanceStatus": "available",
         "Endpoint": {"Address": host or _rds_host(ident, "inst", region), "Port": 5432 if "postgres" in engine else 27017 if engine == "docdb" else 3306},
         "MultiAZ": multi_az, "AvailabilityZone": f"{region}{az}",
         "DBSubnetGroup": _subnet_group(f"{vpc}-db-subnets", vpc, region),
         "VpcSecurityGroups": [{"VpcSecurityGroupId": sg, "Status": "active"}],
         "PubliclyAccessible": False, "StorageEncrypted": True, "BackupRetentionPeriod": 7,
         "EnabledCloudwatchLogsExports": logs or [], "DBParameterGroups": [{"DBParameterGroupName": f"{engine}-custom"}],
         "DeletionProtection": True, "InstanceCreateTime": T0, "TagList": _tags({"Service": ident.split("-")[1]}),
         "PreferredMaintenanceWindow": "sun:18:00-sun:18:30", "PreferredBackupWindow": "17:00-17:30",
         "AutoMinorVersionUpgrade": not ident.startswith("prod-user"),
         "CACertificateIdentifier": "rds-ca-rsa2048-g1",
         "CertificateDetails": {"CAIdentifier": "rds-ca-rsa2048-g1",
                                "ValidTill": NOW + timedelta(days=45 if "user" in ident else 400)}}
    if cluster:
        d["DBClusterIdentifier"] = cluster
        d["AllocatedStorage"] = 1
        d["StorageType"] = "aurora"
    else:
        d.update(storage or {"AllocatedStorage": 200, "StorageType": "gp3", "Iops": 3000, "StorageThroughput": 125})
    return d


def _cluster(ident, engine, ver, region, vpc, sg, members, logs, host_fn=_rds_host, port=3306, sv2=None):
    d = {"DBClusterIdentifier": ident, "DBClusterArn": f"arn:aws:rds:{region}:000:cluster:{ident}",
         "Engine": engine, "EngineVersion": ver, "Status": "available",
         "Endpoint": host_fn(ident, "cluster", region), "ReaderEndpoint": host_fn(ident, "ro", region), "Port": port,
         "MultiAZ": len(members) > 1, "AvailabilityZones": [f"{region}a", f"{region}c"],
         "DBSubnetGroup": f"{vpc}-db-subnets", "VpcSecurityGroups": [{"VpcSecurityGroupId": sg, "Status": "active"}],
         "StorageEncrypted": True, "BackupRetentionPeriod": 14, "EnabledCloudwatchLogsExports": logs,
         "DBClusterParameterGroup": f"{engine}-cluster-custom", "DeletionProtection": True,
         "DBClusterMembers": [{"DBInstanceIdentifier": m, "IsClusterWriter": i == 0} for i, m in enumerate(members)],
         "StorageType": "aurora" if engine != "docdb" else None, "ClusterCreateTime": T0,
         "TagList": _tags({"Service": ident.split("-")[1]})}
    if sv2:
        d["ServerlessV2ScalingConfiguration"] = {"MinCapacity": sv2[0], "MaxCapacity": sv2[1]}
    return {k: v for k, v in d.items() if v is not None}


def _ec2(iid, name, itype, ip, vpc, subnet, sg, engine, port, region, vols):
    return {"InstanceId": iid, "InstanceType": itype, "State": {"Name": "running"},
            "PrivateDnsName": f"ip-{ip.replace('.', '-')}.{region}.compute.internal", "PrivateIpAddress": ip,
            "Placement": {"AvailabilityZone": f"{region}a"}, "VpcId": vpc, "SubnetId": subnet,
            "SecurityGroups": [{"GroupId": sg, "GroupName": "db-ec2-sg"}], "LaunchTime": T0,
            "BlockDeviceMappings": [{"DeviceName": f"/dev/xvd{c}", "Ebs": {"VolumeId": v}} for c, v in zip("ab", vols)],
            "Tags": _tags({"Name": name, "Role": "db", "DBEngine": engine, "DBPort": str(port)})}


def _build():
    R1, R2 = "ap-northeast-2", "ap-northeast-1"
    data = {}

    # ---------------------------------------------------------------- prod / Seoul
    vpc, sg = "vpc-0prod1111", "sg-0prod-db"
    p = data.setdefault(("prod", R1), {})
    p["vpcs"] = {vpc: "prod-vpc"}
    p["sgs"] = {sg: "prod-db-sg", "sg-0prod-ec2": "db-ec2-sg"}
    p["clusters"] = [
        _cluster("prod-order", "aurora-mysql", "8.0.mysql_aurora.3.05.2", R1, vpc, sg,
                 ["prod-order-1", "prod-order-2"], ["audit", "error", "slowquery"]),
        _cluster("prod-catalog", "docdb", "5.0.0", R1, vpc, sg, ["prod-catalog-1"], ["audit", "profiler"],
                 host_fn=_docdb_host, port=27017),
    ]
    p["instances"] = [
        _instance("prod-order-1", "aurora-mysql", "8.0.mysql_aurora.3.05.2", "db.r6g.xlarge", R1, vpc, sg, "prod-order"),
        _instance("prod-order-2", "aurora-mysql", "8.0.mysql_aurora.3.05.2", "db.r6g.xlarge", R1, vpc, sg, "prod-order", az="c"),
        _instance("prod-user-pg", "postgres", "16.3", "db.m6g.large", R1, vpc, sg, multi_az=True,
                  logs=["postgresql", "upgrade"]),
        _instance("prod-catalog-1", "docdb", "5.0.0", "db.r6g.large", R1, vpc, sg, "prod-catalog",
                  host=_docdb_host("prod-catalog-1", "inst", R1)),
    ]
    p["cluster_endpoints"] = [{"DBClusterIdentifier": "prod-order", "EndpointType": "CUSTOM",
                               "Endpoint": "prod-order-analytics.cluster-custom-cabc12xyz.ap-northeast-2.rds.amazonaws.com"}]
    p["ec2"] = [
        _ec2("i-0legacymysql0001", "prod-legacy-mysql01", "r6i.2xlarge", "10.10.21.15", vpc, "subnet-0a1b2c3d4",
             "sg-0prod-ec2", "mysql", 3306, R1, ["vol-0aaa1", "vol-0aaa2"]),
        _ec2("i-0mongo000000002", "prod-mongo-01", "r6i.xlarge", "10.10.22.31", vpc, "subnet-0a1b2c3d4",
             "sg-0prod-ec2", "mongodb", 27017, R1, ["vol-0bbb1", "vol-0bbb2"]),
    ]
    p["volumes"] = {"vol-0aaa1": (50, "gp3", 3000), "vol-0aaa2": (1000, "io2", 16000),
                    "vol-0bbb1": (50, "gp3", 3000), "vol-0bbb2": (500, "gp3", 6000)}
    p["log_groups"] = [
        ("/aws/rds/cluster/prod-order/audit", 90, 52e9), ("/aws/rds/cluster/prod-order/error", 30, 1.2e9),
        ("/aws/rds/cluster/prod-order/slowquery", None, 8.4e9),
        ("/aws/rds/instance/prod-user-pg/postgresql", 14, 3.3e9), ("/aws/rds/instance/prod-user-pg/upgrade", None, 2e5),
        ("/aws/docdb/prod-catalog/audit", 30, 6e8), ("/aws/docdb/prod-catalog/profiler", 7, 2.1e8),
        ("/ec2/db/prod-legacy-mysql01/error", 30, 4e8), ("/ec2/db/prod-legacy-mysql01/slow", 60, 9.1e9),
        ("/ec2/db/prod-mongo-01/mongod", None, 2.4e9),
        ("dms-tasks-prod-dms-01", 14, 7.7e8),
    ]
    p["dms"] = {
        "instances": [{"ReplicationInstanceIdentifier": "prod-dms-01", "ReplicationInstanceArn": "arn:aws:dms:ri:prod-dms-01",
                       "ReplicationInstanceClass": "dms.r5.large", "EngineVersion": "3.5.3",
                       "ReplicationInstanceStatus": "available", "AllocatedStorage": 100, "MultiAZ": False,
                       "PubliclyAccessible": False, "AvailabilityZone": f"{R1}a",
                       "ReplicationSubnetGroup": {"VpcId": vpc, "ReplicationSubnetGroupIdentifier": "prod-dms-subnets"},
                       "VpcSecurityGroups": [{"VpcSecurityGroupId": "sg-0prod-dms"}],
                       "ReplicationInstancePrivateIpAddresses": ["10.10.30.5"], "InstanceCreateTime": T0}],
        "endpoints": [
            {"EndpointIdentifier": "src-legacy-mysql", "EndpointArn": "arn:ep:1", "EndpointType": "SOURCE",
             "EngineName": "mysql", "EngineDisplayName": "MySQL", "ServerName": "legacy-mysql.db.prod.internal",
             "Port": 3306, "SslMode": "none", "Status": "active"},
            {"EndpointIdentifier": "tgt-aurora-order", "EndpointArn": "arn:ep:2", "EndpointType": "TARGET",
             "EngineName": "aurora", "EngineDisplayName": "Amazon Aurora MySQL",
             "ServerName": _rds_host("prod-order", "cluster", R1), "Port": 3306, "SslMode": "require", "Status": "active"},
            {"EndpointIdentifier": "src-mongo", "EndpointArn": "arn:ep:3", "EndpointType": "SOURCE",
             "EngineName": "mongodb", "EngineDisplayName": "MongoDB", "ServerName": "10.10.22.31", "Port": 27017,
             "DatabaseName": "catalog", "SslMode": "none", "Status": "active"},
            {"EndpointIdentifier": "tgt-docdb-catalog", "EndpointArn": "arn:ep:4", "EndpointType": "TARGET",
             "EngineName": "docdb", "EngineDisplayName": "Amazon DocumentDB", "ServerName": "catalog.db.prod.internal",
             "Port": 27017, "DatabaseName": "catalog", "SslMode": "verify-full", "Status": "active"},
        ],
        "tasks": [
            {"ReplicationTaskIdentifier": "legacy-to-aurora-order", "ReplicationTaskArn": "arn:task:1",
             "Status": "running", "MigrationType": "full-load-and-cdc", "SourceEndpointArn": "arn:ep:1",
             "TargetEndpointArn": "arn:ep:2", "ReplicationInstanceArn": "arn:aws:dms:ri:prod-dms-01",
             "ReplicationTaskStats": {"FullLoadProgressPercent": 100, "TablesLoaded": 48, "TablesLoading": 0,
                                      "TablesQueued": 0, "TablesErrored": 0, "StartDate": NOW - timedelta(days=12)},
             "ReplicationTaskCreationDate": NOW - timedelta(days=13)},
            {"ReplicationTaskIdentifier": "mongo-to-docdb-catalog", "ReplicationTaskArn": "arn:task:2",
             "Status": "failed", "MigrationType": "full-load", "SourceEndpointArn": "arn:ep:3",
             "TargetEndpointArn": "arn:ep:4", "ReplicationInstanceArn": "arn:aws:dms:ri:prod-dms-01",
             "ReplicationTaskStats": {"FullLoadProgressPercent": 63, "TablesLoaded": 7, "TablesLoading": 0,
                                      "TablesQueued": 3, "TablesErrored": 1, "StartDate": NOW - timedelta(hours=5),
                                      "StopDate": NOW - timedelta(minutes=40)},
             "StopReason": "Stop Reason FATAL_ERROR Error Level FATAL_ERROR",
             "LastFailureMessage": "Last Error Task 'mongo-to-docdb-catalog' was suspended due to 6 successive "
                                   "unexpected failures Stop Reason FATAL_ERROR Error Level FATAL_ERROR",
             "ReplicationTaskCreationDate": NOW - timedelta(days=1)},
        ],
    }

    # ---------------------------------------------------------------- prod / Tokyo (DR)
    vpc2 = "vpc-0prodtyo22"
    p2 = data.setdefault(("prod", R2), {})
    p2["vpcs"] = {vpc2: "prod-dr-vpc"}
    p2["sgs"] = {"sg-0dr-db": "dr-db-sg"}
    p2["instances"] = [_instance("prod-orderdr-replica", "mysql", "8.0.39", "db.r6g.large", R2, vpc2, "sg-0dr-db",
                                 storage={"AllocatedStorage": 500, "StorageType": "gp3", "Iops": 12000, "StorageThroughput": 500})]

    # ---------------------------------------------------------------- stg / Seoul
    vpc3, sg3 = "vpc-0stg33333", "sg-0stg-db"
    s = data.setdefault(("stg", R1), {})
    s["vpcs"] = {vpc3: "stg-vpc"}
    s["sgs"] = {sg3: "stg-db-sg"}
    s["clusters"] = [_cluster("stg-order", "aurora-postgresql", "15.6", R1, vpc3, sg3, ["stg-order-1"],
                              ["postgresql"], port=5432, sv2=(0.5, 8))]
    s["instances"] = [_instance("stg-order-1", "aurora-postgresql", "15.6", "db.serverless", R1, vpc3, sg3, "stg-order")]
    s["ec2"] = [_ec2("i-0stgmaria000003", "stg-maria-01", "m6i.large", "10.20.21.8", vpc3, "subnet-0stg1",
                     "sg-0stg-ec2", "mariadb", 3306, R1, ["vol-0ccc1"])]
    s["volumes"] = {"vol-0ccc1": (200, "gp3", 3000)}
    s["log_groups"] = [("/aws/rds/cluster/stg-order/postgresql", 7, 9e8)]

    # ---------------------------------------------------------------- Route 53 (계정별 Private Hosted Zone)
    zones = {
        "prod": [("Z0PRODDB", "db.prod.internal", [("vpc-0prod1111", R1), ("vpc-0prodtyo22", R2)], [
            ("order-writer.db.prod.internal", "CNAME", _rds_host("prod-order", "cluster", R1)),
            ("order-reader.db.prod.internal", "CNAME", _rds_host("prod-order", "ro", R1)),
            ("order-analytics.db.prod.internal", "CNAME", "prod-order-analytics.cluster-custom-cabc12xyz.ap-northeast-2.rds.amazonaws.com"),
            ("user.db.prod.internal", "CNAME", _rds_host("prod-user-pg", "inst", R1)),
            ("catalog.db.prod.internal", "CNAME", _docdb_host("prod-catalog", "cluster", R1)),
            ("legacy-mysql.db.prod.internal", "A", "10.10.21.15"),
            ("mongo.db.prod.internal", "A", "10.10.22.31"),
            ("old-billing.db.prod.internal", "CNAME", "prod-billing.cxyz.ap-northeast-2.rds.amazonaws.com"),
        ])],
        "stg": [("Z0STGDB", "db.stg.internal", [("vpc-0stg33333", R1)], [
            ("order.db.stg.internal", "CNAME", _rds_host("stg-order", "cluster", R1)),
            ("maria.db.stg.internal", "A", "10.20.21.8"),
        ])],
        "shared-network": [("Z0SHARED", "svc.corp.internal", [("vpc-0prod1111", R1), ("vpc-0stg33333", R1)], [
            ("order-db.svc.corp.internal", "CNAME", "order-writer.db.prod.internal"),
            ("dr-order-db.svc.corp.internal", "CNAME", _rds_host("prod-orderdr-replica", "inst", R2)),
        ])],
    }
    return data, zones


DATA, ZONES = _build()

LOG_SAMPLES = {
    "slowquery": ["# Time: {t}\n# User@Host: app[app] @ [10.10.1.23]  Id: 81231\n# Query_time: {q:.3f}  Lock_time: 0.000 Rows_sent: 1  Rows_examined: 1834221\nSELECT * FROM orders WHERE customer_id = 9123 ORDER BY created_at DESC LIMIT 1;"],
    "error": ["{t} 0 [Warning] [MY-010055] [Server] IP address '10.10.3.4' could not be resolved",
              "{t} 81233 [Note] [MY-010914] [Server] Aborted connection 81233 to db: 'order' user: 'app' host: '10.10.1.23' (Got timeout reading communication packets)."],
    "audit": ["{t},prod-order-1,app,10.10.1.23,81231,9912,QUERY,order,'SELECT 1',0"],
    "postgresql": ["{t}:10.10.1.40(51234):app@users:[2231]:LOG:  duration: {q:.3f} ms  statement: SELECT id FROM users WHERE email=$1",
                   "{t}::@:[1022]:LOG:  checkpoint complete: wrote 1832 buffers (11.2%)"],
    "mongod": ['{{"t":{{"$date":"{t}"}},"s":"I","c":"COMMAND","msg":"Slow query","attr":{{"ns":"catalog.items","durationMillis":{q:.0f}}}}}'],
    "task": ["{t} [SOURCE_CAPTURE  ]I:  Read next binary log event failed; mysql_binlog_read returned 0",
             "{t} [TARGET_LOAD     ]E:  Failed to load data into table 'catalog.items' [1020403]",
             "{t} [TASK_MANAGER    ]I:  Task is running",
             "{t} [SOURCE_UNLOAD   ]I:  Unload finished for table 'order'.'order_items' (Id = 3). 1823412 rows sent.",
             "{t} [TARGET_LOAD     ]I:  Load finished for table 'order'.'order_items' (Id = 3). 1823412 rows received. 0 rows skipped.",
             "{t} [TARGET_APPLY    ]W:  Target latency 412 seconds, source latency 3 seconds",
             "{t} [SOURCE_CAPTURE  ]I:  Position to start from: mysql-bin-changelog.004512:38123"],
}


# ----------------------------------------------------------------------------- fake boto3

class FakeClient:
    def __init__(self, account: str, service: str, region: str):
        self.account, self.service, self.region = account, service, region
        self.d = DATA.get((account, region), {})

    def can_paginate(self, op):
        return False

    def __getattr__(self, op):
        if op.startswith("_"):
            raise AttributeError(op)
        handler = getattr(self, f"_{self.service}_{op}", None)
        if handler is None:
            return lambda **kw: {}
        return handler

    # sts
    def _sts_get_caller_identity(self, **kw):
        return {"Account": next(a["account_id"] for a in DEMO_CONFIG["accounts"] if a["name"] == self.account)}

    # rds
    def _rds_describe_db_instances(self, **kw):
        return {"DBInstances": self.d.get("instances", [])}

    def _rds_describe_db_clusters(self, **kw):
        return {"DBClusters": self.d.get("clusters", [])}

    def _rds_describe_db_subnet_groups(self, **kw):
        return {"DBSubnetGroups": [_subnet_group(f"{v}-db-subnets", v, self.region) for v in self.d.get("vpcs", {})]}

    def _rds_describe_db_cluster_endpoints(self, **kw):
        return {"DBClusterEndpoints": self.d.get("cluster_endpoints", [])}

    # ec2
    def _ec2_describe_vpcs(self, **kw):
        return {"Vpcs": [{"VpcId": k, "Tags": _tags({"Name": v})} for k, v in self.d.get("vpcs", {}).items()]}

    def _ec2_describe_security_groups(self, **kw):
        return {"SecurityGroups": [{"GroupId": k, "GroupName": v} for k, v in self.d.get("sgs", {}).items()]}

    def _ec2_describe_instance_types(self, InstanceTypes, **kw):
        size = {"large": (2, 16), "xlarge": (4, 32), "2xlarge": (8, 64)}
        out = []
        for t in InstanceTypes:
            fam, sz = t.split(".")
            v, m = size.get(sz, (2, 8))
            if fam.startswith("m"):
                m //= 2
            out.append({"InstanceType": t, "VCpuInfo": {"DefaultVCpus": v}, "MemoryInfo": {"SizeInMiB": m * 1024}})
        return {"InstanceTypes": out}

    def _ec2_describe_instances(self, **kw):
        return {"Reservations": [{"Instances": self.d.get("ec2", [])}]}

    # elbv2 — EC2 DB 가 있는 리전에 내부 NLB 1개 (첫 번째 EC2 DB 를 대상으로)
    def _elb_targets(self):
        return [i for i in self.d.get("ec2", []) if "db" in str(i.get("Tags", "")).lower()][:1]

    def _elbv2_describe_load_balancers(self, **kw):
        if not self._elb_targets():
            return {"LoadBalancers": []}
        return {"LoadBalancers": [{"LoadBalancerArn": f"arn:elb:{self.account}:{self.region}:db-nlb",
                                   "LoadBalancerName": f"{self.account}-db-nlb", "Type": "network",
                                   "Scheme": "internal", "State": {"Code": "active"}, "VpcId": "",
                                   "DNSName": f"{self.account}-db-nlb-0a1b2c.elb.{self.region}.amazonaws.com"}]}

    def _elbv2_describe_listeners(self, **kw):
        return {"Listeners": [{"Protocol": "TCP", "Port": 3306, "DefaultActions": [
            {"Type": "forward", "TargetGroupArn": f"arn:tg:{self.account}:{self.region}:db-tg"}]}]}

    def _elbv2_describe_target_groups(self, **kw):
        if not self._elb_targets():
            return {"TargetGroups": []}
        return {"TargetGroups": [{"TargetGroupArn": f"arn:tg:{self.account}:{self.region}:db-tg",
                                  "TargetGroupName": "db-tg-3306", "Protocol": "TCP", "Port": 3306,
                                  "TargetType": "instance",
                                  "LoadBalancerArns": [f"arn:elb:{self.account}:{self.region}:db-nlb"]}]}

    def _elbv2_describe_target_health(self, **kw):
        return {"TargetHealthDescriptions": [{"Target": {"Id": i["InstanceId"], "Port": 3306},
                                              "TargetHealth": {"State": "healthy"}} for i in self._elb_targets()]}

    def _ec2_describe_volumes(self, VolumeIds, **kw):
        vols = self.d.get("volumes", {})
        return {"Volumes": [{"VolumeId": v, "Size": vols[v][0], "VolumeType": vols[v][1], "Iops": vols[v][2],
                             "Encrypted": v != "vol-0bbb2"} for v in VolumeIds if v in vols]}

    # route53
    def _route53_list_hosted_zones(self, **kw):
        return {"HostedZones": [{"Id": f"/hostedzone/{zid}", "Name": f"{name}.", "Config": {"PrivateZone": True}}
                                for zid, name, _, _ in ZONES.get(self.account, [])]}

    def _route53_get_hosted_zone(self, Id, **kw):
        z = next(z for z in ZONES[self.account] if z[0] == Id)
        return {"VPCs": [{"VPCId": v, "VPCRegion": r} for v, r in z[2]]}

    def _route53_list_resource_record_sets(self, HostedZoneId, **kw):
        z = next(z for z in ZONES[self.account] if z[0] == HostedZoneId)
        rrs = [{"Name": f"{z[1]}.", "Type": "SOA", "TTL": 900, "ResourceRecords": [{"Value": "x"}]}]
        rrs += [{"Name": f"{n}.", "Type": t, "TTL": 300, "ResourceRecords": [{"Value": v}]} for n, t, v in z[3]]
        return {"ResourceRecordSets": rrs}

    # logs
    def _logs_describe_log_groups(self, logGroupNamePrefix=None, logGroupNamePattern=None, **kw):
        out = []
        for name, ret, size in self.d.get("log_groups", []):
            if logGroupNamePrefix and not name.startswith(logGroupNamePrefix):
                continue
            if logGroupNamePattern and logGroupNamePattern.lower() not in name.lower():
                continue
            g = {"logGroupName": name, "storedBytes": int(size), "creationTime": int(T0.timestamp() * 1000)}
            if ret:
                g["retentionInDays"] = ret
            out.append(g)
        return {"logGroups": out}

    def _logs_describe_log_streams(self, logGroupName, **kw):
        base = logGroupName.strip("/").split("/")
        names = ([f"{base[3]}-{n}" for n in (1, 2)] if logGroupName.startswith("/aws/rds/cluster")
                 else [base[-2] if len(base) > 1 else "dms-task-ABCDEF123"])
        return {"logStreams": [{"logStreamName": n, "lastEventTimestamp": int((NOW - timedelta(minutes=i * 3)).timestamp() * 1000),
                                "storedBytes": 10_000_000 * (i + 1)} for i, n in enumerate(names)]}

    def _fake_events(self, group, stream, start, limit, pattern=None):
        lt = group.rsplit("/", 1)[-1]
        lt = "task" if group.startswith("dms-tasks-") else ("mongod" if "mongo" in group else lt)
        lt = "error" if lt == "slow" else lt
        tmpl = LOG_SAMPLES.get(lt, LOG_SAMPLES["error"])
        rnd = random.Random(group + (stream or ""))
        now_ms = int(NOW.timestamp() * 1000)
        evs = []
        for i in range(min(limit, 120)):
            ts = now_ms - i * rnd.randint(5_000, 60_000)
            if ts < start:
                break
            msg = rnd.choice(tmpl).format(t=datetime.fromtimestamp(ts / 1000, tz=timezone.utc).isoformat(),
                                          q=rnd.uniform(1, 30))
            if pattern and pattern.strip('"').lower() not in msg.lower():
                continue
            evs.append({"timestamp": ts, "message": msg, "logStreamName": stream or "stream-1"})
        return sorted(evs, key=lambda e: e["timestamp"])

    def _logs_get_log_events(self, logGroupName, logStreamName, startTime, limit, **kw):
        return {"events": self._fake_events(logGroupName, logStreamName, startTime, limit)}

    def _logs_filter_log_events(self, logGroupName, startTime, limit, filterPattern=None, logStreamNames=None, **kw):
        return {"events": self._fake_events(logGroupName, (logStreamNames or [None])[0], startTime, limit, filterPattern)}

    # 유지관리 / 권장사항
    def _rds_describe_pending_maintenance_actions(self, **kw):
        out = []
        for i in self.d.get("instances", []):
            if i["Engine"] in ("aurora-mysql", "postgres"):
                out.append({"ResourceIdentifier": i["DBInstanceArn"], "PendingMaintenanceActionDetails": [
                    {"Action": "system-update", "Description": "Bug Fixes",
                     "AutoAppliedAfterDate": NOW + timedelta(days=5), "CurrentApplyDate": NOW + timedelta(days=6)}]})
        for c in self.d.get("clusters", []):
            if c["Engine"] == "docdb":
                out.append({"ResourceIdentifier": c["DBClusterArn"], "PendingMaintenanceActionDetails": [
                    {"Action": "os-upgrade", "Description": "New Operating System update is available"}]})
        return {"PendingMaintenanceActions": out}

    def _rds_describe_db_recommendations(self, **kw):
        out = []
        for i in self.d.get("instances", []):
            if not i.get("DBClusterIdentifier"):
                out.append({"RecommendationId": f'rec-{i["DBInstanceIdentifier"]}', "TypeId": "config_recommendation::upscale_instance_iops_v2",
                            "Severity": "medium", "Status": "active", "ResourceArn": i["DBInstanceArn"],
                            "Detection": "**1 instance** is under-provisioned for system IOPS capacity",
                            "Recommendation": "Use a DB instance type with higher default IOPS limits",
                            "Description": "We recommend tuning the database workload or scale up. **Recommendation Criteria:** ...",
                            "RecommendedActions": [{"ContextAttributes": [{"Key": "Under-provisioned instance class", "Value": "Yes"}]}],
                            "Links": [{"Text": "Amazon RDS DB instance storage", "Url": "https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html"}],
                            "UpdatedTime": NOW - timedelta(days=1)})
            out.append({"RecommendationId": f'rec2-{i["DBInstanceIdentifier"]}', "TypeId": "config_recommendation::performance_insights_off",
                        "Severity": "informational", "Status": "active" if "1" in i["DBInstanceIdentifier"] else "resolved",
                        "ResourceArn": i["DBInstanceArn"], "Detection": "Performance Insights is turned off",
                        "Recommendation": "Turn on Performance Insights", "Description": "", "UpdatedTime": NOW - timedelta(days=3)})
        return {"DBRecommendations": out}

    def _ec2_describe_instance_status(self, **kw):
        return {"InstanceStatuses": [{"InstanceId": i["InstanceId"], "Events": [
            {"Code": "system-reboot", "Description": "Scheduled reboot", "NotBefore": NOW + timedelta(days=2),
             "NotAfter": NOW + timedelta(days=2, hours=2)}]} for i in self.d.get("ec2", [])[:1]]}

    # cloudwatch
    def _cloudwatch_list_metrics(self, Namespace=None, Dimensions=None, **kw):
        if Namespace == "AWS/DMS":
            out = []
            for i in self.d.get("dms", {}).get("instances", []):
                ri = i["ReplicationInstanceIdentifier"]
                out.append({"MetricName": "CPUUtilization", "Dimensions": [{"Name": "ReplicationInstanceIdentifier", "Value": ri}]})
                for t in self.d.get("dms", {}).get("tasks", []):
                    out.append({"MetricName": "CPUUtilization", "Dimensions": [
                        {"Name": "ReplicationInstanceIdentifier", "Value": ri},
                        {"Name": "ReplicationTaskIdentifier", "Value": t["ReplicationTaskArn"].rsplit(":", 1)[-1]}]})
            return {"Metrics": out}
        if Namespace == "CWAgent" and not Dimensions:  # 서버 상태: 리전의 모든 인스턴스 (지표 이름만)
            out = []
            for i in self.d.get("ec2", []):
                if "mongo" in i["InstanceId"]:
                    out += [m for m in self._cloudwatch_list_metrics(Namespace=Namespace, Dimensions=[{"Name": "InstanceId", "Value": i["InstanceId"]}])["Metrics"]
                            if not kw.get("MetricName") or m["MetricName"] == kw["MetricName"]]
            return {"Metrics": out}
        iid = (Dimensions or [{}])[0].get("Value", "")
        if Namespace != "CWAgent" or "mongo" not in iid:
            return {"Metrics": []}
        base = [{"Name": "InstanceId", "Value": iid}, {"Name": "InstanceType", "Value": "r6i.xlarge"}]
        return {"Metrics": [{"Namespace": "CWAgent", "MetricName": "mem_used_percent", "Dimensions": base}] + [
            {"Namespace": "CWAgent", "MetricName": "disk_used_percent",
             "Dimensions": base + [{"Name": "path", "Value": p}, {"Name": "device", "Value": "nvme"}, {"Name": "fstype", "Value": "xfs"}]}
            for p in ("/", "/data")]}

    def _cloudwatch_get_metric_data(self, MetricDataQueries, StartTime, EndTime, **kw):
        import math
        out = []
        for q in MetricDataQueries:
            ms = q["MetricStat"]
            name, period = ms["Metric"]["MetricName"], ms["Period"]
            dim = "".join(d["Value"] for d in ms["Metric"]["Dimensions"])
            rnd = random.Random(name + dim)
            scale = {"CPUUtilization": 35, "FreeableMemory": 6e9, "FreeStorageSpace": 120e9, "FreeLocalStorage": 60e9,
                     "ReadIOPS": 800, "WriteIOPS": 400, "NetworkReceiveThroughput": 4e6, "NetworkTransmitThroughput": 9e6,
                     "DatabaseConnections": 120, "ReadLatency": 0.0015, "WriteLatency": 0.003, "VolumeBytesUsed": 300e9,
                     "EBSReadOps": 30000, "EBSWriteOps": 60000, "NetworkIn": 6e8, "NetworkOut": 9e8,
                     "mem_used_percent": 70, "disk_used_percent": 55}.get(name, 10) * rnd.uniform(0.5, 1.3)
            ts, vals = [], []
            t = StartTime.replace(second=0, microsecond=0)
            while t <= EndTime:
                h = t.hour + t.minute / 60
                v = scale * (0.75 + 0.25 * math.sin((h - 6) / 24 * 2 * math.pi)) * rnd.uniform(0.85, 1.15)
                if name in ("CPUUtilization", "mem_used_percent", "disk_used_percent"):
                    v = min(v, 99)
                ts.append(t); vals.append(v)
                t += timedelta(seconds=period)
            out.append({"Id": q["Id"], "Timestamps": ts, "Values": vals})
        return {"MetricDataResults": out}

    # dms
    def _dms_describe_replication_instances(self, **kw):
        return {"ReplicationInstances": self.d.get("dms", {}).get("instances", [])}

    def _dms_describe_endpoints(self, **kw):
        return {"Endpoints": self.d.get("dms", {}).get("endpoints", [])}

    def _dms_describe_events(self, SourceIdentifier=None, **kw):
        return {"Events": [{"SourceIdentifier": SourceIdentifier, "Date": T0, "EventCategories": ["state change"],
                            "Message": "Replication task has started."}]}

    def _dms_describe_replication_tasks(self, Filters=None, WithoutSettings=True, **kw):
        tasks = self.d.get("dms", {}).get("tasks", [])
        if Filters:
            tasks = [t for t in tasks if t["ReplicationTaskArn"] in Filters[0]["Values"]]
        if not WithoutSettings:
            tasks = [{**t, "ReplicationTaskSettings": '{"Logging":{"EnableLogging":true,"CloudWatchLogGroup":"dms-tasks-prod-dms-01",'
                                                      '"CloudWatchLogStream":"dms-task-ABCDEF123"},"TargetMetadata":{"TargetSchema":""}}',
                      "TableMappings": '{"rules":[{"rule-type":"selection","rule-id":"1","object-locator":{"schema-name":"%","table-name":"%"},"rule-action":"include"}]}'}
                     for t in tasks]
        return {"ReplicationTasks": tasks}

    def _dms_describe_table_statistics(self, ReplicationTaskArn, **kw):
        rnd = random.Random(ReplicationTaskArn)
        out = []
        for i, tbl in enumerate(["orders", "order_items", "payments", "customers", "items", "inventory"]):
            out.append({"SchemaName": "order" if i < 4 else "catalog", "TableName": tbl,
                        "Inserts": rnd.randint(0, 50000), "Updates": rnd.randint(0, 20000), "Deletes": rnd.randint(0, 900),
                        "FullLoadRows": rnd.randint(1e5, 5e7), "TableState": "Table error" if i == 4 and "2" in ReplicationTaskArn else "Table completed",
                        "LastUpdateTime": NOW - timedelta(minutes=rnd.randint(1, 300))})
        return {"TableStatistics": out}


class FakeAccount:
    def __init__(self, cfg: dict, default_regions: list[str], exclude_regions=None):
        self.cfg, self.name = cfg, cfg["name"]
        self.account_id = cfg.get("account_id", "")
        self._regions = cfg.get("regions") or default_regions

    def client(self, service, region):
        return FakeClient(self.name, service, region)

    def regions(self):
        return list(self._regions)


# --------------------------------------------------------------------------- VMware vCenter (데모)
_VMS = [
    # vm, name, power, cpu, mem, dc, cluster, host, ip, hostname, os, tags
    ("vm-101", "PG-ERP-DB01", "POWERED_ON", 8, 32768, "판교IDC", "PROD-CL01", "esxi-p01.corp.local", "10.10.20.11",
     "pg-erp-db01.corp.local", "Rocky Linux 9 (64-bit)", {"DBEngine": "mysql", "DBVersion": "8.0.35", "DBPort": "3306"}),
    ("vm-102", "PG-ERP-DB02", "POWERED_ON", 8, 32768, "판교IDC", "PROD-CL01", "esxi-p02.corp.local", "10.10.20.12",
     "pg-erp-db02.corp.local", "Rocky Linux 9 (64-bit)", {"DBEngine": "mysql", "DBVersion": "8.0.35", "DBPort": "3306"}),
    ("vm-110", "GW-ORA-DB01", "POWERED_ON", 16, 65536, "판교IDC", "PROD-CL02", "esxi-p03.corp.local", "10.10.21.5",
     "gw-ora-db01.corp.local", "Oracle Linux 8 (64-bit)", {"DBEngine": "oracle", "DBVersion": "19.21"}),
    ("vm-120", "HR-MSSQL-DB", "POWERED_ON", 4, 16384, "판교IDC", "PROD-CL02", "esxi-p04.corp.local", "10.10.22.7",
     "hr-mssql-db.corp.local", "Microsoft Windows Server 2019 (64-bit)", {}),
    ("vm-130", "TEST-PGSQL-DB", "POWERED_OFF", 2, 8192, "판교IDC", "DEV-CL01", "esxi-d01.corp.local", None,
     None, "", {"DBEngine": "postgresql"}),
    ("vm-140", "LEGACY-db-old", "POWERED_ON", 2, 4096, "분당IDC", "DEV-CL01", "esxi-d02.corp.local", "10.20.5.30",
     "legacy-db-old.corp.local", "CentOS 7 (64-bit)", {}),
    ("vm-150", "WEB-API-01", "POWERED_ON", 4, 8192, "판교IDC", "PROD-CL01", "esxi-p01.corp.local", "10.10.30.2",
     "web-api-01.corp.local", "Ubuntu Linux (64-bit)", {}),   # 이름에 db 없음 → 제외
]


class FakeVCenter:
    """vCenter REST API(/api) 응답 흉내."""
    legacy = False

    def __init__(self, conf):
        self.conf = conf

    def login(self):
        pass

    def logout(self):
        pass

    def get(self, path, **params):
        vms = {v[0]: v for v in _VMS}
        if path == "/vcenter/vm":
            sel = list(vms.values())
            for k, idx in (("datacenters", 5), ("clusters", 6), ("hosts", 7)):
                if k in params:
                    sel = [v for v in sel if v[idx] == params[k]]
            return [{"vm": v[0], "name": v[1], "power_state": v[2], "cpu_count": v[3], "memory_size_MiB": v[4]} for v in sel]
        if path in ("/vcenter/datacenter", "/vcenter/cluster", "/vcenter/host"):
            idx, key = {"/vcenter/datacenter": (5, "datacenter"), "/vcenter/cluster": (6, "cluster"),
                        "/vcenter/host": (7, "host")}[path]
            return [{key: n, "name": n} for n in sorted({v[idx] for v in _VMS})]
        parts = path.split("/")
        if path.startswith("/vcenter/vm/") and path.endswith("/guest/identity"):
            v = vms[parts[3]]
            if v[2] != "POWERED_ON":
                raise RuntimeError("503 VMware Tools not running")
            return {"ip_address": v[8], "host_name": v[9], "full_name": {"default_message": v[10]}}
        if path.startswith("/vcenter/vm/"):
            v = vms[parts[3]]
            return {"cpu": {"count": v[3]}, "memory": {"size_MiB": v[4]},
                    "disks": {"2000": {"capacity": 100 * 1024 ** 3}, "2001": {"capacity": 500 * 1024 ** 3}}}
        if path.startswith("/cis/tagging/tag/"):
            cat, name = path.rsplit("/", 1)[1].split("=", 1)
            return {"name": name, "category_id": cat}
        if path.startswith("/cis/tagging/category/"):
            return {"name": path.rsplit("/", 1)[1]}
        raise RuntimeError(f"404 {path}")

    def post(self, path, body):
        v = {x[0]: x for x in _VMS}[body["object_id"]["id"]]
        return [f"{k}={val}" for k, val in v[11].items()]


class FakeVim:
    """vCenter vim25 (서버 상태) 흉내: VM 마다 CPU · 활성 메모리 · 게스트 디스크."""

    def __init__(self, conf):
        self.conf = conf

    def vm_stats(self):
        out = {}
        for i, v in enumerate(_VMS):
            on = v[2] == "POWERED_ON"
            cpu_pct = [35, 62, 93, 18, 0, 84][i % 6]
            mem_pct = [48, 71, 88, 92, 0, 40][i % 6]
            data_pct = [57, 83, 66, 0, 0, 95][i % 6]
            disks = [{"path": "/", "capacity": 50 * 1024 ** 3, "free": 30 * 1024 ** 3}]
            if data_pct:
                cap = 500 * 1024 ** 3
                disks.append({"path": "/data", "capacity": cap, "free": cap * (100 - data_pct) / 100})
            elif "Windows" in v[10]:
                disks = [{"path": "C:\\", "capacity": 120 * 1024 ** 3, "free": 40 * 1024 ** 3}]
            out[v[0]] = {"power": "poweredOn" if on else "poweredOff",
                         "cpu_mhz": cpu_pct * v[3] * 26 if on else 0, "cpu_max_mhz": v[3] * 2600,
                         "mem_mb": v[4] * mem_pct / 100 if on else 0, "mem_total_mb": v[4],
                         "disks": disks if on else []}
        return out


DEMO_CONFIG["vmware"] = [{"name": "vcenter-pangyo", "host": "vcenter.corp.local", "name_patterns": ["*db*"]}]


# --------------------------------------------------------------------------- S3 / Lambda (데모)
from botocore.exceptions import ClientError  # noqa: E402

# 버킷: 이름, 리전, 크기(GB), 객체 수, 버전 관리, 수명 주기, 퍼블릭 정책, 버킷 PAB
_BUCKETS = {
    "prod": [("prod-order-db-export", "ap-northeast-2", 820, 1_250_000, "Enabled", True, False, True),
             ("prod-dms-cdc-landing", "ap-northeast-2", 2300, 9_800_000, "Enabled", True, False, True),
             ("prod-static-web", "ap-northeast-2", 12, 54_000, "Suspended", False, True, False),
             ("prod-tokyo-dr-backup", "ap-northeast-1", 1500, 320_000, "Enabled", True, False, True)],
    "stg": [("stg-db-dump", "ap-northeast-2", 95, 1_200, None, False, False, False)],
    "shared-network": [("shared-vpc-flowlogs", "ap-northeast-2", 4100, 22_000_000, None, True, False, True)],
}
# 함수: 이름, 런타임, 메모리, 제한 시간, 환경변수, VPC SG, 호출, 오류
_FUNCS = {
    ("prod", "ap-northeast-2"): [
        ("order-settlement-batch", "python3.12", 1024, 900,
         {"DB_HOST": "prod-order.cluster-cabc12xyz.ap-northeast-2.rds.amazonaws.com", "DB_PORT": "3306",
          "DB_PASSWORD_SECRET": "arn:aws:secretsmanager:ap-northeast-2:111111111111:secret:prod/order"},
         "sg-0prod-lambda", 1440, 3),
        ("user-sync-legacy", "python3.8", 256, 60, {"MYSQL_URL": "mysql://app:pw@10.10.21.15:3306/user"},
         "sg-0prod-lambda", 288, 0),
        ("image-resize", "nodejs20.x", 512, 30, {"BUCKET": "prod-static-web"}, None, 52000, 41),
        ("catalog-indexer", None, 2048, 300,
         {"MONGO_URI": "mongodb://prod-catalog.cluster-cabc12xyz.docdb.ap-northeast-2.amazonaws.com:27017"},
         None, 96, 0),
    ],
    ("stg", "ap-northeast-2"): [
        ("stg-report-mailer", "nodejs16.x", 128, 10, {"SMTP_HOST": "smtp.example.com"}, None, 24, 0),
    ],
}
_ALL_BLOCK = ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")


def _cerr(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


def _bucket(self, Bucket):
    for b in _BUCKETS.get(self.account, []):
        if b[0] == Bucket:
            return b
    raise _cerr("NoSuchBucket")


def _s3_list_buckets(self, **kw):
    return {"Buckets": [{"Name": b[0], "BucketRegion": b[1], "CreationDate": T0 + timedelta(days=i * 37)}
                        for i, b in enumerate(_BUCKETS.get(self.account, []))]}


def _s3_get_bucket_encryption(self, Bucket, **kw):
    b = _bucket(self, Bucket)
    if "export" in b[0] or "backup" in b[0]:
        sse = {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": "arn:aws:kms:x:1:key/abcd-1234"}
    else:
        sse = {"SSEAlgorithm": "AES256"}
    return {"ServerSideEncryptionConfiguration": {"Rules": [{"ApplyServerSideEncryptionByDefault": sse,
                                                             "BucketKeyEnabled": True}]}}


def _s3_get_bucket_versioning(self, Bucket, **kw):
    b = _bucket(self, Bucket)
    return {"Status": b[4]} if b[4] else {}


def _s3_get_public_access_block(self, Bucket, **kw):
    if not _bucket(self, Bucket)[7]:
        raise _cerr("NoSuchPublicAccessBlockConfiguration")
    return {"PublicAccessBlockConfiguration": {k: True for k in _ALL_BLOCK}}


def _s3_get_bucket_policy_status(self, Bucket, **kw):
    if not _bucket(self, Bucket)[6]:
        raise _cerr("NoSuchBucketPolicy")
    return {"PolicyStatus": {"IsPublic": True}}


def _s3_get_bucket_lifecycle_configuration(self, Bucket, **kw):
    if not _bucket(self, Bucket)[5]:
        raise _cerr("NoSuchLifecycleConfiguration")
    return {"Rules": [{"Status": "Enabled", "Transitions": [{"Days": 30, "StorageClass": "STANDARD_IA"}],
                       "Expiration": {"Days": 365}},
                      {"Status": "Enabled", "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}]}


def _s3_get_bucket_logging(self, Bucket, **kw):
    return {"LoggingEnabled": {"TargetBucket": "shared-s3-access-logs"}} if self.account == "prod" else {}


def _s3_get_bucket_replication(self, Bucket, **kw):
    if Bucket == "prod-order-db-export":
        return {"ReplicationConfiguration": {"Rules": [{"Destination": {"Bucket": "arn:aws:s3:::prod-tokyo-dr-backup"}}]}}
    raise _cerr("ReplicationConfigurationNotFoundError")


def _s3_get_bucket_tagging(self, Bucket, **kw):
    return {"TagSet": [{"Key": "Owner", "Value": "dba" if "db" in Bucket or "backup" in Bucket else "platform"}]}


def _s3_get_object_lock_configuration(self, Bucket, **kw):
    if "backup" in Bucket:
        return {"ObjectLockConfiguration": {"ObjectLockEnabled": "Enabled"}}
    raise _cerr("ObjectLockConfigurationNotFoundError")


def _s3control_get_public_access_block(self, **kw):
    if self.account == "prod":
        raise _cerr("NoSuchPublicAccessBlockConfiguration")
    return {"PublicAccessBlockConfiguration": {k: True for k in _ALL_BLOCK}}


def _lambda_list_functions(self, **kw):
    out = []
    for name, rt, mem, to, env, sg, _, _ in _FUNCS.get((self.account, self.region), []):
        f = {"FunctionName": name, "FunctionArn": f"arn:aws:lambda:{self.region}:1:function:{name}",
             "MemorySize": mem, "Timeout": to, "Architectures": ["arm64" if mem >= 1024 else "x86_64"],
             "CodeSize": 3_400_000, "Handler": "app.handler", "Role": f"arn:aws:iam::1:role/{name}-role",
             "LastModified": (NOW - timedelta(days=len(name) * 9)).strftime("%Y-%m-%dT%H:%M:%S.000+0000"),
             "Environment": {"Variables": env}, "PackageType": "Zip" if rt else "Image"}
        if rt:
            f["Runtime"] = rt
        if sg:
            f["VpcConfig"] = {"VpcId": "vpc-0prod1111", "SubnetIds": ["subnet-0a1b2c3d4"], "SecurityGroupIds": [sg]}
        out.append(f)
    return {"Functions": out}


_orig_lg = FakeClient._logs_describe_log_groups
_orig_lm = FakeClient._cloudwatch_list_metrics
_orig_md = FakeClient._cloudwatch_get_metric_data
_orig_sg = FakeClient._ec2_describe_security_groups


def _logs_describe_log_groups(self, logGroupNamePrefix=None, **kw):
    if logGroupNamePrefix == "/aws/lambda/":
        return {"logGroups": [{"logGroupName": f"/aws/lambda/{f[0]}", "storedBytes": 50_000_000 * (i + 1),
                               **({"retentionInDays": 30} if i % 2 == 0 else {})}
                              for i, f in enumerate(_FUNCS.get((self.account, self.region), []))]}
    return _orig_lg(self, logGroupNamePrefix=logGroupNamePrefix, **kw)


def _cloudwatch_list_metrics(self, Namespace=None, MetricName=None, **kw):
    if Namespace == "AWS/S3":
        out = []
        for b in _BUCKETS.get(self.account, []):
            if b[1] != self.region:
                continue
            st = "StandardStorage" if MetricName == "BucketSizeBytes" else "AllStorageTypes"
            out.append({"MetricName": MetricName, "Dimensions": [{"Name": "BucketName", "Value": b[0]},
                                                                 {"Name": "StorageType", "Value": st}]})
        return {"Metrics": out}
    return _orig_lm(self, Namespace=Namespace, **({"MetricName": MetricName} if MetricName else {}), **kw)


def _cloudwatch_get_metric_data(self, MetricDataQueries, StartTime, EndTime, **kw):
    ns = MetricDataQueries[0]["MetricStat"]["Metric"]["Namespace"] if MetricDataQueries else ""
    if ns not in ("AWS/S3", "AWS/Lambda"):
        return _orig_md(self, MetricDataQueries, StartTime, EndTime, **kw)
    out = []
    for q in MetricDataQueries:
        m = q["MetricStat"]["Metric"]
        dims = {d["Name"]: d["Value"] for d in m["Dimensions"]}
        if ns == "AWS/S3":
            b = next(x for x in _BUCKETS.get(self.account, []) if x[0] == dims["BucketName"])
            v = b[2] * 1024 ** 3 if m["MetricName"] == "BucketSizeBytes" else b[3]
        else:
            f = next(x for x in _FUNCS.get((self.account, self.region), []) if x[0] == dims["FunctionName"])
            v = {"Invocations": f[6], "Errors": f[7], "Throttles": 2 if f[7] > 10 else 0,
                 "Duration": f[3] * 1000 * (0.85 if f[0] == "order-settlement-batch" else 0.2)}[m["MetricName"]]
        out.append({"Id": q["Id"], "Timestamps": [EndTime], "Values": [v]})
    return {"MetricDataResults": out}


def _ec2_describe_security_groups(self, **kw):
    res = _orig_sg(self, **kw)
    for g in res["SecurityGroups"]:
        if g["GroupId"] in ("sg-0prod-db", "sg-0prod-ec2"):
            g["IpPermissions"] = [{"IpProtocol": "tcp", "FromPort": 3306, "ToPort": 3306,
                                   "UserIdGroupPairs": [{"GroupId": "sg-0prod-lambda"}]}]
    return res


for _fn in (_s3_list_buckets, _s3_get_bucket_encryption, _s3_get_bucket_versioning, _s3_get_public_access_block,
            _s3_get_bucket_policy_status, _s3_get_bucket_lifecycle_configuration, _s3_get_bucket_logging,
            _s3_get_bucket_replication, _s3_get_bucket_tagging, _s3_get_object_lock_configuration,
            _s3control_get_public_access_block, _lambda_list_functions, _logs_describe_log_groups,
            _cloudwatch_list_metrics, _cloudwatch_get_metric_data, _ec2_describe_security_groups):
    setattr(FakeClient, _fn.__name__, _fn)

# 접속 검사 위치 (데모): 이 서버(VDI) 직접 검사 + EC2 모니터링 서버·인터넷 PC 는 규칙 분석/업로드
DEMO_CONFIG["network"] = {"timeout_seconds": 1, "locations": [
    {"id": "vdi", "name": "폐쇄망 VDI", "type": "vdi", "mode": "local", "source_cidrs": ["10.20.30.0/24"]},
    {"id": "mon", "name": "모니터링 서버 (EC2)", "type": "ec2", "mode": "agent", "account": "prod",
     "region": "ap-northeast-2", "private_ip": "10.10.5.20", "vpc_id": "vpc-0prod1111",
     "security_groups": ["sg-0prod-lambda"]},
    {"id": "inet", "name": "인터넷 PC", "type": "internet", "mode": "agent"},
]}


# --------------------------------------------------------------------------- Alibaba Cloud (데모)
DEMO_CONFIG["alicloud"] = {"accounts": [{"name": "ali-cn", "profile": "demo", "regions": ["cn-shanghai", "cn-hangzhou"]}]}

_ALI = {
    ("rds", "cn-shanghai", "DescribeDBInstances"): {"Items": {"DBInstance": [
        {"DBInstanceId": "rm-uf6demo01", "DBInstanceDescription": "cn-order-db", "Engine": "MySQL", "EngineVersion": "8.0",
         "DBInstanceClass": "mysql.n4.large.2c", "DBInstanceStatus": "Running", "DBInstanceType": "Primary",
         "Category": "HighAvailability", "ZoneId": "cn-shanghai-l", "VpcId": "vpc-uf6demo", "VSwitchId": "vsw-uf6a",
         "PayType": "Prepaid", "ExpireTime": "2026-12-01T00:00:00Z", "CreateTime": "2024-03-02T01:00:00Z"},
        {"DBInstanceId": "rr-uf6demo02", "DBInstanceDescription": "cn-order-db-ro", "Engine": "MySQL", "EngineVersion": "8.0",
         "DBInstanceClass": "mysql.n2.medium.1", "DBInstanceStatus": "Running", "DBInstanceType": "Readonly",
         "MasterInstanceId": "rm-uf6demo01", "Category": "Basic", "ZoneId": "cn-shanghai-l", "VpcId": "vpc-uf6demo",
         "PayType": "Postpaid", "CreateTime": "2024-05-02T01:00:00Z"}]}, "TotalRecordCount": 2},
    ("rds", "cn-shanghai", "DescribeDBInstanceAttribute"): {"Items": {"DBInstanceAttribute": [
        {"EngineVersion": "8.0", "DBInstanceCPU": "2", "DBInstanceMemory": 4096, "DBInstanceStorage": 200,
         "DBInstanceStorageType": "cloud_essd", "MaintainTime": "18:00Z-22:00Z", "DeletionProtection": False,
         "AutoUpgradeMinorVersion": "Auto", "Port": "3306"}]}},
    ("rds", "cn-shanghai", "DescribeDBInstanceNetInfo"): {"DBInstanceNetInfos": {"DBInstanceNetInfo": [
        {"IPType": "Private", "ConnectionString": "rm-uf6demo01.mysql.rds.aliyuncs.com", "Port": "3306", "IPAddress": "172.16.1.10"},
        {"IPType": "Public", "ConnectionString": "rm-uf6demo01o.mysql.rds.aliyuncs.com", "Port": "3306", "IPAddress": "47.100.1.2"}]}},
    ("rds", "cn-shanghai", "DescribeDBInstanceIPArrayList"): {"Items": {"DBInstanceIPArray": [
        {"DBInstanceIPArrayName": "default", "SecurityIPList": "172.16.0.0/16,10.10.5.20"},
        {"DBInstanceIPArrayName": "ops", "SecurityIPList": "0.0.0.0/0"}]}},
    ("rds", "cn-shanghai", "DescribeBackupPolicy"): {"BackupRetentionPeriod": "7", "PreferredBackupTime": "19:00Z-20:00Z"},
    ("polardb", "cn-hangzhou", "DescribeDBClusters"): {"Items": {"DBCluster": [
        {"DBClusterId": "pc-bp1demo", "DBClusterDescription": "cn-game-polar", "DBType": "MySQL", "DBVersion": "8.0",
         "DBClusterStatus": "Running", "VpcId": "vpc-bp1demo", "VSwitchId": "vsw-bp1a", "ZoneId": "cn-hangzhou-i",
         "PayType": "Postpaid", "StorageUsed": "53687091200", "CreateTime": "2023-11-11T02:00:00Z", "DeletionLock": 1,
         "DBNodes": {"DBNode": [
             {"DBNodeId": "pi-bp1w01", "DBNodeRole": "Writer", "DBNodeClass": "polar.mysql.x4.large", "ZoneId": "cn-hangzhou-i"},
             {"DBNodeId": "pi-bp1r01", "DBNodeRole": "Reader", "DBNodeClass": "polar.mysql.x4.large", "ZoneId": "cn-hangzhou-j"}]}}]},
        "TotalRecordCount": 1},
    ("polardb", "cn-hangzhou", "DescribeDBClusterEndpoints"): {"Items": [
        {"EndpointType": "Cluster", "AddressItems": [{"NetType": "Private", "ConnectionString": "pc-bp1demo.rwlb.rds.aliyuncs.com", "Port": "3306"}]},
        {"EndpointType": "Primary", "AddressItems": [{"NetType": "Private", "ConnectionString": "pc-bp1demo.mysql.polardb.rds.aliyuncs.com", "Port": "3306"}]}]},
    ("polardb", "cn-hangzhou", "DescribeDBClusterAttribute"): {"DBMinorVersion": "8.0.1", "MaintainTime": "17:00Z-18:00Z"},
    ("polardb", "cn-hangzhou", "DescribeDBClusterAccessWhitelist"): {"Items": {"DBClusterIPArray": [
        {"DBClusterIPArrayName": "default", "SecurityIps": "10.0.0.0/8"}]}},
    ("polardb", "cn-hangzhou", "DescribeBackupPolicy"): {"DataLevel1BackupRetentionPeriod": "3", "PreferredBackupTime": "18:00Z-19:00Z"},
    ("ecs", "cn-shanghai", "DescribeInstances"): {"Instances": {"Instance": [
        {"InstanceId": "i-uf6demodb", "InstanceName": "cn-legacy-mysql", "InstanceType": "ecs.g7.xlarge", "Cpu": 4, "Memory": 16384,
         "Status": "Running", "ZoneId": "cn-shanghai-l", "HostName": "cn-legacy-mysql",
         "VpcAttributes": {"VpcId": "vpc-uf6demo", "VSwitchId": "vsw-uf6a", "PrivateIpAddress": {"IpAddress": ["172.16.1.50"]}},
         "SecurityGroupIds": {"SecurityGroupId": ["sg-uf6demo"]},
         "Tags": {"Tag": [{"TagKey": "Role", "TagValue": "db"}, {"TagKey": "DBEngine", "TagValue": "mysql"},
                          {"TagKey": "DBPort", "TagValue": "3306"}]}},
        {"InstanceId": "i-uf6demoweb", "InstanceName": "cn-web-01", "Status": "Running", "Tags": {"Tag": []}}]}, "TotalCount": 2},
    ("ecs", "cn-shanghai", "DescribeSecurityGroupAttribute"): {
        "SecurityGroupName": "cn-db-sg", "VpcId": "vpc-uf6demo",
        "Permissions": {"Permission": [{"IpProtocol": "TCP", "PortRange": "3306/3306", "SourceCidrIp": "172.16.0.0/16",
                                        "Policy": "Accept", "Direction": "ingress", "Description": "app"}]}},
    ("vpc", "cn-shanghai", "DescribeVpcs"): {"Vpcs": {"Vpc": [{"VpcId": "vpc-uf6demo", "VpcName": "cn-prod-vpc"}]}, "TotalCount": 1},
}

_ALI_DTS = {
    "SYNC": [{"DtsJobId": "dtsdemo01", "DtsJobName": "kr-to-cn-order-sync", "Status": "Synchronizing", "Delay": 1200,
              "SourceEndpoint": {"EngineName": "MySQL", "InstanceID": "kr-live-order", "Region": "ap-northeast-2"},
              "DestinationEndpoint": {"EngineName": "MySQL", "InstanceID": "rm-uf6demo01", "Region": "cn-shanghai"},
              "DataInitializationStatus": {"Status": "Finished", "Percent": "100"},
              "DataSynchronizationStatus": {"Status": "Synchronizing"}, "CreateTime": "2025-02-10T03:00:00Z"}],
    "MIGRATION": [{"DtsJobId": "dtsdemo02", "DtsJobName": "cn-stat-migration", "Status": "MigrationFailed",
                   "ErrorMessage": "DTS-1020042 Execute sql error: Table stat.t1 does not exist",
                   "SourceEndpoint": {"EngineName": "MySQL", "InstanceID": "rm-uf6demo01"},
                   "DestinationEndpoint": {"EngineName": "PolarDB", "InstanceID": "pc-bp1demo"},
                   "DataInitializationStatus": {"Status": "Failed", "Percent": "64"}, "CreateTime": "2025-11-01T03:00:00Z"}],
}


# ---- 알리바바 유지관리 · 이벤트 · PrivateZone · 로드밸런서 · DB 로그 (데모)
_ALI.update({
    ("rds", "cn-shanghai", "DescribeActiveOperationTasks"): {"Items": [
        {"InsName": "rm-uf6demo01", "DbType": "mysql", "TaskType": "rds_apsaradb_upgrade", "TaskTypeEn": "Minor version upgrade",
         "ImpactEn": "Transient disconnection", "Status": 3, "SwitchTime": "2026-12-05T18:00:00Z", "Deadline": "2026-12-10T18:00:00Z"}],
        "TotalRecordCount": 1},
    ("polardb", "cn-hangzhou", "DescribePendingMaintenanceActions"): {"Items": [
        {"DBClusterId": "pc-bp1demo", "TaskType": "DatabaseSoftwareUpgrading", "Status": 2,
         "SwitchTime": "2026-12-12T17:00:00Z", "Deadline": "2026-12-20T17:00:00Z"}], "TotalRecordCount": 1},
    ("rds", "cn-shanghai", "DescribeEvents"): {"EventItems": {"EventItems": [
        {"EventId": 1, "EventName": "HaSwitch", "EventType": "NetworkInterruption", "EventReason": "primary instance failure",
         "ResourceName": "rm-uf6demo01", "ResourceType": "instance", "EventTime": (NOW - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")},
        {"EventId": 2, "EventName": "MinorVersionUpgrade", "EventType": "InstanceMaintenance", "EventReason": "scheduled",
         "ResourceName": "rm-uf6demo01", "ResourceType": "instance", "EventTime": (NOW - timedelta(days=4)).strftime("%Y-%m-%dT%H:%M:%SZ")}]}, "TotalRecordCount": 2},
    ("pvtz", None, "DescribeZones"): {"Zones": {"Zone": [
        {"ZoneId": "zone-demo1", "ZoneName": "cn.internal", "RecordCount": 2, "IsPtr": False, "Remark": "중국 내부 도메인"}]},
        "TotalItems": 1},
    ("pvtz", None, "DescribeZoneInfo"): {"BindVpcs": {"Vpc": [{"VpcId": "vpc-uf6demo", "RegionId": "cn-shanghai"}]}},
    ("pvtz", None, "DescribeZoneRecords"): {"Records": {"Record": [
        {"Rr": "order-db", "Type": "CNAME", "Value": "rm-uf6demo01.mysql.rds.aliyuncs.com", "Ttl": 60},
        {"Rr": "legacy-db", "Type": "A", "Value": "172.16.1.50", "Ttl": 60}]}, "TotalItems": 2},
    ("slb", "cn-shanghai", "DescribeLoadBalancers"): {"LoadBalancers": {"LoadBalancer": [
        {"LoadBalancerId": "lb-uf6demo", "LoadBalancerName": "cn-legacy-db-lb", "Address": "172.16.1.200",
         "AddressType": "intranet", "LoadBalancerStatus": "active", "VpcId": "vpc-uf6demo"}]}, "TotalCount": 1},
    ("slb", "cn-shanghai", "DescribeLoadBalancerAttribute"): {
        "ListenerPortsAndProtocol": {"ListenerPortAndProtocol": [{"ListenerPort": 3306, "ListenerProtocol": "tcp"}]},
        "BackendServers": {"BackendServer": [{"ServerId": "i-uf6demodb", "Weight": 100}]}},
    ("slb", "cn-shanghai", "DescribeHealthStatus"): {"BackendServers": {"BackendServer": [
        {"ServerId": "i-uf6demodb", "Port": 3306, "ServerHealthStatus": "normal"}]}},
    ("alb", "cn-shanghai", "ListLoadBalancers"): {"LoadBalancers": [
        {"LoadBalancerId": "alb-demo", "LoadBalancerName": "cn-web-alb", "DNSName": "alb-demo.cn-shanghai.alb.aliyuncs.com",
         "AddressType": "Internet", "LoadBalancerStatus": "Active", "VpcId": "vpc-uf6demo"}]},
    ("alb", "cn-shanghai", "ListServerGroups"): {"ServerGroups": [
        {"ServerGroupId": "sgp-demo", "ServerGroupName": "web", "ServerGroupType": "Instance", "Protocol": "HTTP",
         "RelatedLoadBalancerIds": ["alb-demo"]}]},
    ("alb", "cn-shanghai", "ListServerGroupServers"): {"Servers": [
        {"ServerId": "i-uf6demoweb", "ServerType": "Ecs", "Port": 80, "Status": "Available"}]},
    ("rds", "cn-shanghai", "DescribeErrorLogs"): {"Items": {"ErrorLog": [
        {"CreateTime": "2026-11-23T02:50:00Z", "ErrorInfo": "[ERROR] [MY-010584] Replica I/O for channel '': error reconnecting to source"},
        {"CreateTime": "2026-11-23T02:40:00Z", "ErrorInfo": "[Warning] Aborted connection 123 to db: 'order'"}]}, "TotalRecordCount": 2},
    ("rds", "cn-shanghai", "DescribeSlowLogRecords"): {"Items": {"SQLSlowRecord": [
        {"ExecutionStartTime": "2026-11-23T02:55:00Z", "QueryTimes": 8, "QueryTimeMS": 8120, "ParseRowCounts": 1500000,
         "DBName": "order", "SQLText": "SELECT * FROM orders WHERE email = 'kim@example.com'"}]}, "TotalRecordCount": 1},
    ("polardb", "cn-hangzhou", "DescribeSlowLogRecords"): {"Items": {"SQLSlowRecord": [
        {"ExecutionStartTime": "2026-11-23T02:30:00Z", "QueryTimes": 3, "ParseRowCounts": 90000, "DBName": "game",
         "DBNodeId": "pi-bp1w01", "SQLText": "UPDATE score SET v = v + 1 WHERE uid = 7"}]}, "TotalRecordCount": 1},
})

# 알리바바 CloudMonitor 마지막 값 (서버 상태 데모)
_ALI_CMS = {
    ("cn-shanghai", "CpuUsage"): [{"instanceId": "rm-uf6demo01", "Average": 72.4}, {"instanceId": "rr-uf6demo02", "Average": 21.0}],
    ("cn-shanghai", "MemoryUsage"): [{"instanceId": "rm-uf6demo01", "Average": 91.2}, {"instanceId": "rr-uf6demo02", "Average": 55.0}],
    ("cn-shanghai", "DiskUsage"): [{"instanceId": "rm-uf6demo01", "Average": 64.0}, {"instanceId": "rr-uf6demo02", "Average": 61.5}],
    ("cn-shanghai", "MySQL_ThreadsConnected"): [{"instanceId": "rm-uf6demo01", "Average": 182}, {"instanceId": "rr-uf6demo02", "Average": 37}],
    ("cn-shanghai", "CPUUtilization"): [{"instanceId": "i-uf6demodb", "Average": 41.0}],
    ("cn-shanghai", "memory_usedutilization"): [{"instanceId": "i-uf6demodb", "Average": 83.5}],
    ("cn-shanghai", "diskusage_utilization"): [{"instanceId": "i-uf6demodb", "device": "/dev/vda1", "mountpoint": "/", "Average": 40.0},
                                               {"instanceId": "i-uf6demodb", "device": "/dev/vdb", "mountpoint": "/data", "Average": 77.0}],
    ("cn-hangzhou", "cluster_cpu_utilization"): [{"clusterId": "pc-bp1demo", "nodeId": "pi-bp1w01", "Average": 55.0},
                                                 {"clusterId": "pc-bp1demo", "nodeId": "pi-bp1r01", "Average": 12.0}],
    ("cn-hangzhou", "cluster_memory_utilization"): [{"clusterId": "pc-bp1demo", "nodeId": "pi-bp1w01", "Average": 68.0},
                                                    {"clusterId": "pc-bp1demo", "nodeId": "pi-bp1r01", "Average": 45.0}],
    ("cn-hangzhou", "cluster_total_connections"): [{"clusterId": "pc-bp1demo", "nodeId": "pi-bp1w01", "Average": 240},
                                                   {"clusterId": "pc-bp1demo", "nodeId": "pi-bp1r01", "Average": 96}],
}

_OSS_LIST = b"""<?xml version="1.0" encoding="UTF-8"?><ListAllMyBucketsResult><Buckets>
<Bucket><Name>cn-order-backup</Name><Location>oss-cn-shanghai</Location><CreationDate>2024-03-02T01:00:00.000Z</CreationDate><StorageClass>Standard</StorageClass></Bucket>
<Bucket><Name>cn-static-public</Name><Location>oss-cn-hangzhou</Location><CreationDate>2023-07-01T01:00:00.000Z</CreationDate><StorageClass>Standard</StorageClass></Bucket>
</Buckets><IsTruncated>false</IsTruncated></ListAllMyBucketsResult>"""
_OSS_BUCKET = {
    "cn-order-backup": {
        "bucketInfo": b"<BucketInfo><Bucket><AccessControlList><Grant>private</Grant></AccessControlList><Versioning>Enabled</Versioning><ServerSideEncryptionRule><SSEAlgorithm>KMS</SSEAlgorithm></ServerSideEncryptionRule></Bucket></BucketInfo>",
        "stat": b"<BucketStat><Storage>536870912000</Storage><ObjectCount>12000</ObjectCount></BucketStat>",
        "publicAccessBlock": b"<PublicAccessBlockConfiguration><BlockPublicAccess>true</BlockPublicAccess></PublicAccessBlockConfiguration>",
        "policyStatus": b"<PolicyStatus><IsPublic>false</IsPublic></PolicyStatus>",
        "lifecycle": b"<LifecycleConfiguration><Rule><ID>r1</ID><Status>Enabled</Status><Expiration><Days>90</Days></Expiration></Rule></LifecycleConfiguration>"},
    "cn-static-public": {
        "bucketInfo": b"<BucketInfo><Bucket><AccessControlList><Grant>public-read</Grant></AccessControlList><Versioning></Versioning><ServerSideEncryptionRule><SSEAlgorithm>None</SSEAlgorithm></ServerSideEncryptionRule></Bucket></BucketInfo>",
        "stat": b"<BucketStat><Storage>1073741824</Storage><ObjectCount>3400</ObjectCount></BucketStat>"},
}
_FC_FUNCS = {"cn-shanghai": [
    {"functionName": "cn-order-sync", "runtime": "python3.10", "memorySize": 512, "timeout": 60, "handler": "index.handler",
     "lastModifiedTime": "2026-10-01T03:00:00Z", "environmentVariables": {"DB_HOST": "rm-uf6demo01.mysql.rds.aliyuncs.com", "DB_PASSWORD": "x"},
     "vpcConfig": {"vpcId": "vpc-uf6demo", "vSwitchIds": ["vsw-uf6a"], "securityGroupId": "sg-uf6demo"},
     "logConfig": {"project": "fc-logs", "logstore": "order"}},
    {"functionName": "cn-old-report", "runtime": "nodejs12", "memorySize": 128, "timeout": 10, "handler": "index.handler"}]}


def demo_ali_oss(self, method, host, resource, query=""):
    """데모: OSS 응답 (XML)."""
    from .alicloud import AliError
    if resource == "/":
        return _OSS_LIST
    bucket, _, sub = resource.strip("/").partition("/?")
    v = (_OSS_BUCKET.get(bucket) or {}).get(sub)
    if v is None:
        raise AliError("NoSuchConfiguration" if sub != "publicAccessBlock" else "NoSuchPublicAccessBlockConfiguration", "none", 404)
    return v


def demo_ali_roa(self, method, host, path, action, version, query=None):
    """데모: Function Compute 3.0 ListFunctions."""
    region = host.split(".")[1] if host.count(".") >= 3 else ""
    return {"functions": _FC_FUNCS.get(region, [])}


def demo_ali_call(self, product, region, action, params=None):
    """데모: 알리바바 API 대신 고정 응답. MongoDB 는 권한 없음 오류를 흉내낸다."""
    from .alicloud import AliError
    if action == "DescribeRegions":
        return {"Regions": {"Region": [{"RegionId": "cn-shanghai"}, {"RegionId": "cn-hangzhou"}]}}
    if action == "DescribeDtsJobs":
        return {"DtsJobList": _ALI_DTS.get((params or {}).get("JobType"), []) if region == "cn-shanghai" else []}
    if action == "GetCallerIdentity":
        return {"AccountId": "1234567890123456"}
    if product == "cms" and action == "DescribeMetricLast":
        return {"Code": "200", "Datapoints": json.dumps(_ALI_CMS.get((region, params["MetricName"]), []))}
    if product == "mongo":
        raise AliError("Forbidden.RAM", "User not authorized to operate on the specified resource.", 403)
    return _ALI.get((product, region, action)) or {}


# ----------------------------------------------------------------------------- 임직원 (Slack 가짜 응답)
# 가상의 인물 (실제 사람 아님)
_SLACK_FIELDS = {"Xf01": "LDAP", "Xf02": "자리", "Xf03": "내선", "Xf04": "입사일", "Xf05": "퇴사일"}
# 입사일 · 퇴사일 (Slack 프로필 사용자 정의 필드 — 적지 않은 사람도 있음)
_SLACK_DATES = {"U001": ("2018-03-02", ""), "U002": ("2021.07.01", ""), "U003": ("2024-11-18", ""),
                "U006": ("2023년 1월 2일", "")}
_SLACK_PEOPLE = [
    # id, 실명, 표시 이름, 메일, 직함, 전화, 상태 텍스트, 상태 이모지, LDAP, 자리, 비활성, 게스트
    ("U001", "김하늘", "Haneul Kim", "haneul.kim@example.com", "DBA", "010-0000-0001", "", "", "haneul.kim", "본관 7층 A-12", False, False),
    ("U002", "이도윤", "Doyun Lee", "doyun.lee@example.com", "백엔드 개발", "", "연차", ":palm_tree:", "doyun.lee", "본관 6층 B-03", False, False),
    ("U003", "박서연", "Seoyeon Park", "seoyeon.park@example.com", "플랫폼 엔지니어", "010-0000-0003", "In a meeting", ":spiral_calendar_pad:", "seoyeon.park", "본관 7층 A-15", False, False),
    ("U004", "최민준", "Minjun Choi", "minjun.choi@example.com", "보안", "", "", "", "minjun.choi", "별관 2층", True, False),
    ("U005", "Alex Morgan", "", "alex.morgan@partner.example.net", "외부 협력사", "", "", "", "", "", False, True),
    # 표시 이름에 "영어(한글)" 을 함께 쓰고, 이름 발음에 영어 이름의 한글 읽기를 적는 형식
    ("U006", "Chris(정우진)", "Chris(정우진)", "chris.jung@example.com", "DB운영팀/팀원", "010-0000-0006", "", "", "chris.jung",
     "본관 7층 A-20", False, False),
]
_SLACK_READING = {"U006": "크리스"}  # 이름 발음 (name_pronunciation)
_SLACK_PHOTO_BG = {"U001": "#3b82f6", "U002": "#10b981", "U003": "#a855f7", "U006": "#f59e0b"}  # 사진 없는 사람은 첫 글자로


def _demo_photo(bg: str) -> str:
    """데모용 사진: 사람 모양 SVG (외부 이미지 없이)."""
    svg = (f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><rect width='100' height='100' fill='{bg}'/>"
           "<circle cx='50' cy='38' r='18' fill='#fff' fill-opacity='.85'/>"
           "<path d='M14 100c4-22 18-32 36-32s32 10 36 32z' fill='#fff' fill-opacity='.85'/></svg>")
    return "data:image/svg+xml," + urllib.parse.quote(svg)


# 사내 HR API 가짜 응답 (가상의 인물) — 최민준은 HR 에 없음(퇴사), 한지민은 Slack 계정이 없음
_HR_PEOPLE = [
    # UserIdx, UserId, UserName, EnName, Email, CellPhone, DeptName, PositionName, GradeName, CrewSyncType
    (1001, "haneul.kim", "김하늘", "Haneul", "haneul.kim@example.com", "010-0000-0001", "DB운영팀", "팀장", "팀장", "Google"),
    (1002, "doyun.lee", "이도윤", "Doyun", "doyun.lee@example.com", "010-0000-0002", "백엔드개발팀", "팀원", "팀원", "Google"),
    (1003, "seoyeon.park", "박서연", "Seoyeon", "seoyeon.park@example.com", "010-0000-0003", "플랫폼팀", "팀원", "팀원", "Google"),
    (1006, "chris.jung", "정우진", "Chris", "chris.jung@example.com", "010-0000-0006", "DB운영팀", "팀원", "팀원", "Google"),
    (1007, "jimin.han", "한지민", "Jimin", "jimin.han@example.com", "010-0000-0007", "인프라운영팀", "팀원", "팀원", "Google"),
    (2001, "ex_alex.m", "Alex Morgan", "Alex", "alex.morgan@partner.example.net", "010-0000-0101", "협력사", "미지정", "미지정",
     "Out"),
]


class FakeHr:
    """데모: 사내 HR API 대신 고정 응답 (HrClient 와 같은 users())."""

    def __init__(self, token=""):
        pass

    @staticmethod
    def raw():
        keys = ("UserIdx", "UserId", "UserName", "EnName", "Email", "CellPhone", "DeptName", "PositionName", "GradeName",
                "CrewSyncType")
        return [{**dict(zip(keys, r)), "CorpEmail": None, "IsUse": 1} for r in _HR_PEOPLE]

    def users(self):
        from .people.hr import normalize_hr
        return [normalize_hr(r) for r in self.raw()]


class FakeSlack:
    """데모: Slack Web API 대신 고정 응답 (users.list · team.profile.get · users.profile.get · users.getPresence)."""

    def __init__(self, token=""):
        pass

    @staticmethod
    def _profile(row):
        sid, real, disp, mail, title, phone, st, emo, ldap, seat, _, _ = row
        return {"real_name": real, "display_name": disp, "email": mail, "title": title, "phone": phone,
                "name_pronunciation": _SLACK_READING.get(sid, ""),
                **({"image_72": _demo_photo(_SLACK_PHOTO_BG[sid]), "image_512": _demo_photo(_SLACK_PHOTO_BG[sid])}
                   if sid in _SLACK_PHOTO_BG else {}),
                "status_text": st, "status_emoji": emo, "status_expiration": 0,
                "fields": {"Xf01": {"value": ldap}, "Xf02": {"value": seat}, "Xf03": {"value": f"7{sid[-3:]}"},
                           "Xf04": {"value": _SLACK_DATES.get(sid, ("", ""))[0]},
                           "Xf05": {"value": _SLACK_DATES.get(sid, ("", ""))[1]}}}

    def users(self):
        out = [{"id": r[0], "team_id": "T0DEMO", "deleted": r[10], "is_restricted": r[11], "is_bot": False,
                "tz": "Asia/Seoul", "profile": self._profile(r)} for r in _SLACK_PEOPLE]
        return out + [{"id": "B001", "team_id": "T0DEMO", "is_bot": True, "profile": {"real_name": "dba-radar"}}]

    def field_labels(self):
        return dict(_SLACK_FIELDS)

    def profile(self, user_id):
        return next(self._profile(r) for r in _SLACK_PEOPLE if r[0] == user_id)

    def presence(self, user_id):
        return "active" if user_id in ("U001", "U003") else "away"
