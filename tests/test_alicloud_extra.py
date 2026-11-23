"""알리바바 추가 서비스: DB 로그 · 유지관리 · 이벤트 · PrivateZone · CLB/ALB/NLB · OSS · Function Compute (가짜 응답)."""
import hashlib
import hmac
import os
import re
import tempfile
import time
import unittest
import urllib.parse
from datetime import datetime, timezone

from tests import ROOT  # noqa: F401
from tests.test_alicloud import FakeAcct
from dbaradar.alicloud import client, dblogs, network, ops, storage
from dbaradar.alicloud.client import AliError


class FakeAcct2(FakeAcct):
    def token_pages(self, product, region, action, list_key, params=None, page_size=100):
        return self.call(product, region, action, params).get(list_key) or []

    def caller_account_id(self):
        return "1234567890123456"


# ---------------------------------------------------------------- 서명
class SignTest(unittest.TestCase):
    def test_oss_documented_example(self):
        # 알리바바 OSS 문서의 서명 예제
        auth = client.oss_auth("44CF9590006BF252F707", "OtxrzxIsfpFjA7SwPzILwy8Bw21TLhquhboDYROV", "PUT",
                               "Thu, 17 Nov 2005 18:49:58 GMT", "/oss-example/nelson",
                               {"X-OSS-Meta-Author": "foo@bar.com", "X-OSS-Magic": "abracadabra"},
                               "ODBGOERFMDMzQTczRUY3NUE3NzA5QzdFNUYzMDQxNEM=", "text/html")
        self.assertEqual(auth, "OSS 44CF9590006BF252F707:26NBxoKdsyly4EDv6inkoDft/yA=")

    def test_acs3_matches_reference(self):
        c = {"ak": "AKID", "sk": "SECRET", "token": "TOK"}
        now = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)
        h = client.acs3_headers(c, "GET", "123.cn-shanghai.fc.aliyuncs.com", "/2023-03-30/functions",
                                {"limit": "100"}, "ListFunctions", "2023-03-30", now=now, nonce="n1")
        signed = h["Authorization"].split("SignedHeaders=")[1].split(",")[0]
        self.assertEqual(signed, "host;x-acs-action;x-acs-content-sha256;x-acs-date;x-acs-security-token;x-acs-signature-nonce;x-acs-version")
        # 문서 규칙대로 따로 계산
        lower = {k: v for k, v in h.items() if k != "Authorization"}
        empty = hashlib.sha256(b"").hexdigest()
        canon = "\n".join(["GET", "/2023-03-30/functions", "limit=100",
                           "".join(f"{k}:{lower[k]}\n" for k in sorted(lower)), ";".join(sorted(lower)), empty])
        sts = "ACS3-HMAC-SHA256\n" + hashlib.sha256(canon.encode()).hexdigest()
        self.assertTrue(h["Authorization"].endswith("Signature=" + hmac.new(b"SECRET", sts.encode(), hashlib.sha256).hexdigest()))
        self.assertEqual(h["x-acs-content-sha256"], empty)


# ---------------------------------------------------------------- DB 로그
class DbLogsTest(unittest.TestCase):
    def test_rds_error_and_slow(self):
        acct = FakeAcct2({"rds:DescribeErrorLogs": {"Items": {"ErrorLog": [
            {"CreateTime": "2026-11-23T02:40:00Z", "ErrorInfo": "old"}, {"CreateTime": "2026-11-23T02:50:00Z", "ErrorInfo": "new"}]}},
            "rds:DescribeSlowLogRecords": {"Items": {"SQLSlowRecord": [
                {"ExecutionStartTime": "2026-11-23T02:55:00Z", "QueryTimeMS": 8120, "ParseRowCounts": 10, "DBName": "o", "SQLText": "SELECT 1"}]}}})
        d = {"kind": "AliRDS", "region": "cn-shanghai", "id": "rm-1"}
        self.assertEqual([e["message"] for e in dblogs.fetch(acct, d, "error")], ["new", "old"])     # 최신 순
        slow = dblogs.fetch(acct, d, "slow")[0]
        self.assertEqual((slow["secs"], slow["db"]), (8.12, "o"))

    def test_kinds_and_window_format(self):
        self.assertEqual(dblogs.kinds({"kind": "PolarDB"}), ("slow",))
        self.assertEqual(dblogs.kinds({"kind": "ECS"}), ())
        seen = {}

        class Spy(FakeAcct2):
            def call(self, product, region, action, params=None):
                seen.update(params or {})
                return {}
        dblogs.fetch(Spy({}), {"kind": "AliMongo", "region": "r", "id": "dds-1"}, "slow", 60)
        self.assertRegex(seen["StartTime"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z$")                 # API 규칙: UTC 분 단위


# ---------------------------------------------------------------- 유지관리 · 이벤트
class OpsTest(unittest.TestCase):
    def test_maint(self):
        acct = FakeAcct2({"rds:DescribeActiveOperationTasks": {"Items": [
            {"InsName": "rm-1", "TaskTypeEn": "Minor version upgrade", "SwitchTime": "2026-12-05T18:00:00Z", "Deadline": "2026-12-10T18:00:00Z"}]},
            "polardb:DescribePendingMaintenanceActions": {"Items": [{"DBClusterId": "pc-1", "TaskType": "DatabaseSoftwareUpgrading"}]}})
        rows = ops.collect_maint(acct, "cn-shanghai", {})
        self.assertEqual([(r["source"], r["resource"], r["db_ref"]) for r in rows],
                         [("AliRDS", "rm-1", ("ali-t", "cn-shanghai", "AliRDS", "rm-1")),
                          ("PolarDB", "pc-1", ("ali-t", "cn-shanghai", "PolarDB", "pc-1"))])
        self.assertEqual(rows[0]["current_apply"].year, 2026)

    def test_polardb_denied_keeps_rds(self):
        acct = FakeAcct2({"rds:DescribeActiveOperationTasks": {"Items": [{"InsName": "rm-1"}]}},
                         denied={"polardb:DescribePendingMaintenanceActions"})
        self.assertEqual(len(ops.collect_maint(acct, "r", {})), 1)

    def test_events_categories(self):
        self.assertEqual(ops.categories("HaSwitch", "NetworkInterruption"), ["failover", "failure"])
        self.assertEqual(ops.categories("MinorVersionUpgrade", "InstanceMaintenance"), ["maintenance"])
        self.assertEqual(ops.categories("Something", "Notice"), ["notification"])
        acct = FakeAcct2({"rds:DescribeEvents": {"EventItems": {"EventItems": [
            {"EventName": "HaSwitch", "EventType": "x", "ResourceName": "rm-1", "EventTime": "2026-11-20T03:10:00Z"}]}}})
        e = ops.collect_events(acct, "r", {})[0]
        self.assertEqual((e["service"], e["source_id"], e["rtype"]), ("AliRDS", "rm-1", "event"))


# ---------------------------------------------------------------- PrivateZone · LB
class NetworkTest(unittest.TestCase):
    def test_privatezone(self):
        acct = FakeAcct2({"pvtz:DescribeZones": {"Zones": {"Zone": [{"ZoneId": "z1", "ZoneName": "cn.internal"},
                                                                     {"ZoneId": "z2", "ZoneName": "1.16.172.in-addr.arpa", "IsPtr": True}]}},
                          "pvtz:DescribeZoneInfo": {"BindVpcs": {"Vpc": [{"VpcId": "vpc-1", "RegionId": "cn-shanghai"}]}},
                          "pvtz:DescribeZoneRecords": {"Records": {"Record": [
                              {"Rr": "@", "Type": "A", "Value": "10.0.0.1"}, {"Rr": "db", "Type": "CNAME", "Value": "rm-1.mysql.rds.aliyuncs.com."}]}}})
        rows = network.collect_dns(acct, "global", {})
        recs = [(r["name"], r["values"]) for r in rows if r["type"] == "record"]
        self.assertEqual(recs, [("cn.internal", ["10.0.0.1"]), ("db.cn.internal", ["rm-1.mysql.rds.aliyuncs.com"])])
        self.assertEqual([z["zone"] for z in rows if z["type"] == "zone"], ["cn.internal"])          # PTR 영역 제외

    def test_lb(self):
        acct = FakeAcct2({
            "slb:DescribeLoadBalancers": {"LoadBalancers": {"LoadBalancer": [{"LoadBalancerId": "lb-1", "AddressType": "intranet", "Address": "10.0.0.9"}]}},
            "slb:DescribeLoadBalancerAttribute": {"BackendServers": {"BackendServer": [{"ServerId": "i-1"}]},
                                                 "ListenerPortsAndProtocol": {"ListenerPortAndProtocol": [{"ListenerPort": 3306, "ListenerProtocol": "tcp"}]}},
            "slb:DescribeHealthStatus": {"BackendServers": {"BackendServer": [{"ServerId": "i-1", "Port": 3306, "ServerHealthStatus": "abnormal"}]}},
            "nlb:ListLoadBalancers": {"LoadBalancers": [{"LoadBalancerId": "nlb-1", "AddressType": "Internet", "DNSName": "nlb-1.x"}]},
            "nlb:ListServerGroups": {"ServerGroups": [{"ServerGroupId": "g1", "ServerGroupType": "Ip", "RelatedLoadBalancerIds": ["nlb-1"]}]},
            "nlb:ListServerGroupServers": {"Servers": [{"ServerId": "eni-1", "ServerIp": "10.0.0.5", "Port": 5432, "Status": "Available"}]}},
            denied={"alb:ListLoadBalancers"})                                                             # ALB 권한 없어도 나머지는
        rows = {r["lb_arn"]: r for r in network.collect_lb(acct, "r", {})}
        clb = rows["lb-1"]
        self.assertEqual((clb["lb_type"], clb["scheme"], clb["listeners"], clb["targets"][0]["health"]),
                         ("clb", "internal", ["TCP:3306"], "unhealthy"))
        nlb = rows["nlb-1"]
        self.assertEqual((nlb["scheme"], nlb["target_type"], nlb["targets"][0]["id"]), ("internet-facing", "ip", "10.0.0.5"))


# ---------------------------------------------------------------- OSS · FC
class StorageTest(unittest.TestCase):
    def test_oss(self):
        from dbaradar import demo

        class O(FakeAcct2):
            oss = demo.demo_ali_oss
        rows = {b["name"]: b for b in storage.collect_oss(O({}), "global", {})}
        self.assertEqual((rows["cn-order-backup"]["public"], rows["cn-order-backup"]["encryption"],
                          rows["cn-order-backup"]["lifecycle_rules"], rows["cn-order-backup"]["size_bytes"]),
                         ("blocked", "KMS", 1, 536870912000))
        self.assertEqual((rows["cn-static-public"]["public"], rows["cn-static-public"]["encryption"]), ("public", "없음"))
        self.assertEqual(rows["cn-static-public"]["region"], "cn-hangzhou")

    def test_fc_never_keeps_env_values(self):
        from dbaradar import demo

        class F(FakeAcct2):
            roa = demo.demo_ali_roa
        rows = {f["name"]: f for f in storage.collect_fc(F({}), "cn-shanghai", {})}
        f = rows["cn-order-sync"]
        self.assertNotIn("environmentVariables", f)
        self.assertEqual(f["env_keys"], ["DB_HOST", "DB_PASSWORD"])
        self.assertEqual(f["env_hosts"], ["rm-uf6demo01.mysql.rds.aliyuncs.com"])
        self.assertEqual(rows["cn-old-report"]["runtime_status"], "deprecated")
        self.assertEqual(storage.collect_fc(F({}), "cn-beijing", {}), [])

    def test_fc_runtime_status(self):
        self.assertEqual(storage.runtime_status("python3.10"), "ok")
        self.assertEqual(storage.runtime_status("custom-container"), "image")


# ---------------------------------------------------------------- 화면 (데모: AWS + 알리바바)
class PagesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cwd = os.getcwd()
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.chdir(cls.tmp.name)
        import app as A
        cls.client = A.create_app(demo=True).test_client()
        for _ in range(120):
            if A.svc().ready:
                break
            time.sleep(0.5)
        cls.snap = A.svc().snapshot()

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def body(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, url)
        return r.get_data(as_text=True)

    def test_pages_show_alibaba_rows(self):
        cases = {"/domains?cloud=ali": "order-db.cn.internal", "/elb?cloud=ali": "cn-legacy-db-lb",
                 "/s3?cloud=ali": "cn-static-public", "/lambda?cloud=ali": "cn-order-sync",
                 "/events?cloud=ali": "HaSwitch", "/maintenance?cloud=ali": "Minor version upgrade"}
        for url, text in cases.items():
            with self.subTest(url=url):
                self.assertIn(text, self.body(url))
        self.assertNotIn("cn-static-public", self.body("/s3?cloud=aws"))                           # 클라우드 필터

    def test_links_between_resources(self):
        d = next(d for d in self.snap["dbs"] if d["id"] == "rm-uf6demo01")
        self.assertEqual([x["name"] for x in d["domains"]], ["order-db.cn.internal"])
        self.assertTrue(d["maint"] and d["events"])
        ecs = next(d for d in self.snap["dbs"] if d["id"] == "i-uf6demodb")
        self.assertEqual([x["lb_name"] for x in ecs["elb"]], ["cn-legacy-db-lb"])                  # CLB → ECS 설치형 DB
        fn = next(f for f in self.snap["lambdas"] if f["name"] == "cn-order-sync")
        self.assertEqual([l["db_label"] for l in fn["db_links"]], ["cn-order-db"])                  # FC 환경변수 호스트 → DB

    def test_alibaba_log_view(self):
        d = next(d for d in self.snap["dbs"] if d["id"] == "rm-uf6demo01")
        q = urllib.parse.quote(d["key"], safe="")
        body = self.body(f"/logs/ali?key={q}&type=error&minutes=1440")
        self.assertIn("Replica I/O", body)
        body = self.body(f"/logs/ali?key={q}&type=slow&minutes=1440")
        self.assertIn("8.12", body)
        self.assertIn('id="ali-logs"', self.body("/logs"))
        self.assertIn("/logs/ali?", self.body("/db?key=" + q).replace("&amp;", "&"))
        ecs = next(d for d in self.snap["dbs"] if d["id"] == "i-uf6demodb")
        self.assertEqual(self.client.get("/logs/ali?key=" + urllib.parse.quote(ecs["key"], safe="")).status_code, 404)

    def test_log_view_permission_message(self):
        from unittest import mock
        import app as A
        d = next(d for d in self.snap["dbs"] if d["id"] == "rm-uf6demo01")
        q = urllib.parse.quote(d["key"], safe="")
        with mock.patch.object(A.svc(), "ali_log_events", side_effect=AliError("Forbidden", "not authorized", 403)):
            body = self.body(f"/logs/ali?key={q}&type=slow")
        self.assertIn("rds:DescribeSlowLogRecords", body)
        self.assertIn("권한 없음", body)

    def test_neutral_headings(self):
        self.assertIn("S3 · OSS", self.body("/s3"))
        self.assertIn("Lambda · Function Compute", self.body("/lambda"))
        self.assertIn("PrivateZone", self.body("/domains"))

    def test_menu_labels(self):
        nav = re.findall(r"<nav>(.*?)</nav>", self.body("/"), re.S)[0]
        for t in ("S3 · OSS", "Lambda · FC", "내부 도메인", "로드밸런서", "이벤트", "유지관리"):
            self.assertIn(t, nav)


if __name__ == "__main__":
    unittest.main()
