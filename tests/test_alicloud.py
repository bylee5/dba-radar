"""알리바바: 요청 서명, 세부 조회 권한 없음 처리, 화이트리스트 · 보안그룹."""
import base64
import hashlib
import hmac
import json
import unittest
import urllib.parse
from unittest import mock

from tests import ROOT  # noqa: F401
from dbaradar import alicloud
from dbaradar.alicloud import AliError, client


def reference_signature(params: dict, secret: str) -> str:
    """알리바바 RPC 서명 v1 (문서 기준, 프로그램 코드와 별도로 구현)."""
    enc = lambda s: urllib.parse.quote(str(s), safe="~")  # noqa: E731
    canon = "&".join(f"{enc(k)}={enc(v)}" for k, v in sorted(params.items()))
    sts = "GET&%2F&" + enc(canon)
    return base64.b64encode(hmac.new((secret + "&").encode(), sts.encode(), hashlib.sha1).digest()).decode()


class SignatureTest(unittest.TestCase):
    def test_reference_matches_documented_example(self):
        # 알리바바 공식 문서의 서명 예제 (AccessKeySecret = testsecret)
        params = {"AccessKeyId": "testid", "Action": "DescribeRegions", "Format": "XML", "SignatureMethod": "HMAC-SHA1",
                  "SignatureNonce": "3ee8c1b8-83d3-44af-a94f-4e0ad82fd6cf", "SignatureVersion": "1.0",
                  "Timestamp": "2016-02-23T12:46:24Z", "Version": "2014-05-26"}
        self.assertEqual(reference_signature(params, "testsecret"), "OLeaidS1JvxuMvnyHOwuJ+uX5qY=")

    def test_rpc_signs_like_reference(self):
        captured = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"RequestId": "x"}'

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            return Resp()

        with mock.patch.object(client.urllib.request, "urlopen", fake_urlopen):
            out = client._rpc({"ak": "AKID", "sk": "SECRET", "token": "TOK"}, "ecs.aliyuncs.com", "2014-05-26",
                                "DescribeRegions", {"RegionId": "cn-shanghai", "Tags": [{"Key": "a"}]}, 5)
        self.assertEqual(out, {"RequestId": "x"})
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(captured["url"]).query, keep_blank_values=True))
        sig = q.pop("Signature")
        self.assertEqual(q["SecurityToken"], "TOK")
        self.assertEqual(json.loads(q["Tags"]), [{"Key": "a"}])
        self.assertEqual(sig, reference_signature(q, "SECRET"))


class FakeAcct:
    """AliAccount 대신: 응답 표 + 권한 없는 API 목록."""

    def __init__(self, responses, denied=()):
        self.name, self.account_id = "ali-t", "123"
        self.responses, self.denied = responses, set(denied)

    def call(self, product, region, action, params=None):
        if f"{product}:{action}" in self.denied:
            e = AliError("Forbidden.RAM", "User not authorized", 403)
            e.api, e.account = f"{product}:{action}", self.name
            raise e
        return self.responses.get(f"{product}:{action}", {})

    def pages(self, product, region, action, list_path, params=None, page_size=100):
        return alicloud.dig(self.call(product, region, action, params), list_path) or []


RDS_LIST = {"Items": {"DBInstance": [{"DBInstanceId": "rm-1", "DBInstanceDescription": "game-db", "Engine": "MySQL",
                                      "EngineVersion": "8.0", "DBInstanceStatus": "Running", "DBInstanceClass": "mysql.n2.medium.1",
                                      "DBInstanceType": "Primary"}]}}
RDS_WL = {"Items": {"DBInstanceIPArray": [{"DBInstanceIPArrayName": "default", "SecurityIPList": "10.0.0.0/8,0.0.0.0/0"}]}}


class PartialDeniedTest(unittest.TestCase):
    def setUp(self):
        alicloud.PARTIAL_DENIED.clear()

    def test_list_kept_when_detail_denied(self):
        acct = FakeAcct({"rds:DescribeDBInstances": RDS_LIST},
                        denied={"rds:DescribeDBInstanceAttribute", "rds:DescribeDBInstanceNetInfo",
                                "rds:DescribeDBInstanceIPArrayList", "rds:DescribeBackupPolicy"})
        rows = alicloud.collect_rds(acct, "cn-shanghai", {})
        dbs = [r for r in rows if not r.get("_sg")]
        self.assertEqual([d["name"] for d in dbs], ["game-db"])
        self.assertEqual(dbs[0]["engine"], "mysql")
        # 화이트리스트를 못 읽었으면 빈 규칙을 만들지 않음 (접속 검사에서 '차단' 으로 오판 방지)
        self.assertEqual([r for r in rows if r.get("_sg")], [])
        self.assertIn("rds:DescribeDBInstanceIPArrayList", alicloud.partial_denied("ali-t"))

    def test_whitelist_becomes_rule(self):
        acct = FakeAcct({"rds:DescribeDBInstances": RDS_LIST, "rds:DescribeDBInstanceIPArrayList": RDS_WL})
        rows = alicloud.collect_rds(acct, "cn-shanghai", {})
        sg = [r for r in rows if r.get("_sg")]
        self.assertEqual(len(sg), 1)
        self.assertEqual(sg[0]["id"], "wl:rm-1")
        self.assertEqual(sorted(sg[0]["rules"][0]["cidrs"]), ["0.0.0.0/0", "10.0.0.0/8"])
        db = [r for r in rows if not r.get("_sg")][0]
        self.assertIn("0.0.0.0/0", db["whitelist"])

    def test_list_denied_raises(self):
        acct = FakeAcct({}, denied={"rds:DescribeDBInstances"})
        with self.assertRaises(AliError):
            alicloud.collect_rds(acct, "cn-shanghai", {})


ECS_LIST = {"Instances": {"Instance": [
    {"InstanceId": "i-1", "InstanceName": "game-db-01", "Status": "Running", "InstanceType": "ecs.c6.large",
     "OSName": "CentOS 7.9 64位", "VpcAttributes": {"VpcId": "vpc-1", "PrivateIpAddress": {"IpAddress": ["10.1.1.1"]}},
     "SecurityGroupIds": {"SecurityGroupId": ["sg-1"]}, "Tags": {"Tag": []}},
    {"InstanceId": "i-2", "InstanceName": "admin", "Status": "Running", "InstanceType": "ecs.c6.large",
     "Tags": {"Tag": [{"TagKey": "Team", "TagValue": "dbt"}]}},
    {"InstanceId": "i-3", "InstanceName": "web", "Status": "Running", "Tags": {"Tag": []}}]}}
SETTINGS = {"ec2_db": {"name_patterns": ["*db*"], "tags": {"Team": ["dbt"]}}}


class EcsTest(unittest.TestCase):
    def setUp(self):
        alicloud.PARTIAL_DENIED.clear()

    def test_match_by_name_or_tag(self):
        rows = alicloud.collect_ecs(FakeAcct({"ecs:DescribeInstances": ECS_LIST}), "cn-shanghai", SETTINGS)
        dbs = {r["id"]: r for r in rows if not r.get("_sg")}
        self.assertEqual(sorted(dbs), ["i-1", "i-2"])
        self.assertEqual(dbs["i-1"]["private_ip"], "10.1.1.1")
        self.assertEqual(dbs["i-1"]["os"], "CentOS 7.9 64位")
        self.assertEqual(dbs["i-2"]["match"], "Team=dbt")

    def test_security_group_denied_makes_no_empty_rule(self):
        acct = FakeAcct({"ecs:DescribeInstances": ECS_LIST}, denied={"ecs:DescribeSecurityGroupAttribute", "vpc:DescribeVpcs"})
        rows = alicloud.collect_ecs(acct, "cn-shanghai", SETTINGS)
        self.assertEqual([r for r in rows if r.get("_sg")], [])
        self.assertEqual(set(alicloud.partial_denied("ali-t")), {"ecs:DescribeSecurityGroupAttribute", "vpc:DescribeVpcs"})

    def test_security_group_rules(self):
        sg = {"SecurityGroupName": "db-sg", "VpcId": "vpc-1", "Permissions": {"Permission": [
            {"IpProtocol": "TCP", "PortRange": "3306/3306", "SourceCidrIp": "10.0.0.0/8", "Policy": "Accept", "Direction": "ingress"},
            {"IpProtocol": "TCP", "PortRange": "22/22", "SourceCidrIp": "1.2.3.4/32", "Policy": "Drop", "Direction": "ingress"}]}}
        rows = alicloud.collect_ecs(FakeAcct({"ecs:DescribeInstances": ECS_LIST, "ecs:DescribeSecurityGroupAttribute": sg}),
                                    "cn-shanghai", SETTINGS)
        sgs = [r for r in rows if r.get("_sg")]
        self.assertEqual(len(sgs), 1)
        self.assertEqual([(x["from"], x["cidrs"]) for x in sgs[0]["rules"]], [(3306, ["10.0.0.0/8"])])  # Drop 규칙 제외


class RegionSafeTest(unittest.TestCase):
    def test_unsupported_region_is_empty(self):
        class Unsupported(FakeAcct):
            def call(self, *a, **k):
                raise AliError("InvalidRegionId", "not supported")
        self.assertEqual(alicloud.collect_polardb(Unsupported({}), "me-east-1", {}), [])


class DatasetTest(unittest.TestCase):
    def test_redis_not_collected(self):
        self.assertNotIn("ali_redis", alicloud.DATASETS)
        self.assertNotIn("ali_redis", alicloud.COLLECTORS)


if __name__ == "__main__":
    unittest.main()
