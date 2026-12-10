"""서버 상태: CloudWatch · CloudMonitor · vCenter 가짜 응답으로 칸 값 · 색 · 화면 확인 (실제 클라우드 접속 없음)."""
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

from tests import ROOT  # noqa: F401
from dbaradar import serverstatus as ss
from dbaradar import vmware

GIB = 1024 ** 3
NOW = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
ST = ss.settings({})


def db(kind, ident, **kw):
    return {"key": f"k-{ident}", "id": ident, "label": kw.pop("label", ident), "account": "prod", "region": "ap-northeast-2",
            "kind": kind, "role": "instance", "status": "available", "engine": kw.pop("engine", "mysql"), **kw}


class FakeCW:
    """CloudWatch: 지표 이름별 마지막 값, CWAgent 목록."""

    def __init__(self, values, agent=()):
        self.values, self.agent, self.queries = values, list(agent), []

    def can_paginate(self, op):
        return False

    def list_metrics(self, Namespace, MetricName, **kw):
        return {"Metrics": [m for m in self.agent if m["MetricName"] == MetricName]}

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime, **kw):
        out = []
        for q in MetricDataQueries:
            m = q["MetricStat"]["Metric"]
            self.queries.append(m)
            dims = {d["Name"]: d["Value"] for d in m["Dimensions"]}
            v = self.values.get((m["MetricName"], next(iter(dims.values()))))
            out.append({"Id": q["Id"], "Timestamps": [EndTime - timedelta(minutes=10), EndTime] if v is not None else [],
                        "Values": [1.0, v] if v is not None else []})
        return {"MetricDataResults": out}


class FakeAcct:
    def __init__(self, cw):
        self.cw = cw

    def client(self, service, region):
        return self.cw


class FakeAli:
    def __init__(self, data, fail=()):
        self.data, self.fail, self.calls = data, set(fail), []

    def call(self, product, region, action, params=None):
        self.calls.append((product, action, params["MetricName"]))
        if params["MetricName"] in self.fail:
            raise RuntimeError("InvalidMetric")
        return {"Code": "200", "Datapoints": json.dumps(self.data.get(params["MetricName"], []))}


class BasicsTest(unittest.TestCase):
    def test_settings_and_level(self):
        self.assertEqual((ST["warn"], ST["bad"], ST["data_path"]), (60, 80, "/data"))
        st = ss.settings({"server_status": {"warn": 70, "bad": 85, "data_path": "/u01",
                                            "ali_metrics": {"PolarDB": {"conn": "my_conn"}}}})
        self.assertEqual((st["warn"], st["bad"], st["data_path"]), (70, 85, "/u01"))
        self.assertEqual(st["ali"]["PolarDB"]["conn"], "my_conn")
        self.assertEqual((ST["change_pp"], ST["change_rel"]), (5, 20))                    # '바뀐 칸' 표시 기준 기본값
        self.assertEqual(ss.settings({"server_status": {"change_pp": 10, "change_rel": 30}})["change_pp"], 10)
        self.assertEqual(st["ali"]["PolarDB"]["cpu"], "cluster_cpu_utilization")     # 나머지는 기본값 유지
        self.assertEqual(ss.ALI_METRICS["PolarDB"]["conn"], "cluster_total_connections")  # 기본값은 바뀌지 않음
        self.assertEqual([ss.level(v, ST) for v in (None, 10, 59.9, 60, 79.9, 80, 100)],
                         ["na", "ok", "ok", "warn", "warn", "bad", "bad"])
        self.assertEqual((ss.gib_of("2 vCPU / 16 GiB"), ss.gib_of("0.5 GiB"), ss.gib_of("")), (16.0, 0.5, None))

    def test_tile_level_and_sort(self):
        a = ss.finish({**ss.new_tile(db("RDS", "a")), "cpu": 95.0, "mem": 10.0}, ST)
        b = ss.finish({**ss.new_tile(db("RDS", "b")), "cpu": 65.0}, ST)
        c = ss.finish({**ss.new_tile(db("RDS", "c")), "cpu": 5.0, "data": {"pct": 50.0}}, ST)
        d = ss.finish(ss.new_tile(db("RDS", "d")), ST)
        e = ss.finish({**ss.new_tile(db("VM", "e", status="stopped")), "cpu": 99.0}, ST)
        self.assertEqual([t["level"] for t in (a, b, c, d, e)], ["bad", "warn", "ok", "na", "stopped"])
        self.assertEqual(a["lv"], {"cpu": "bad", "mem": "ok", "data": "na", "conn": "na"})
        self.assertEqual(d["why"]["cpu"], "값 없음")
        x = ss.finish({**ss.new_tile(db("RDS", "x", label="0-first")), "cpu": 1.0}, ST)
        z = ss.finish({**ss.new_tile(db("RDS", "z", label="z-last")), "cpu": 99.0}, ST)
        order = [t["id"] for t in sorted([z, e, d, x, c, b, a], key=ss.sort_key)]
        self.assertEqual(order, ["x", "a", "b", "c", "e", "z", "d"])                 # 이름순 고정 (색과 무관), CPU 없으면(d) 맨 아래
        self.assertEqual(ss.summary([a, b, c, d, e]), {"bad": 1, "warn": 1, "ok": 1, "na": 1, "stopped": 1, "total": 5})


class AwsTest(unittest.TestCase):
    def test_rds_aurora_ec2(self):
        cw = FakeCW({("CPUUtilization", "rds1"): 42.0, ("FreeableMemory", "rds1"): 4 * GIB,
                     ("FreeStorageSpace", "rds1"): 20 * GIB, ("DatabaseConnections", "rds1"): 12.4,
                     ("CPUUtilization", "au1"): 91.0, ("FreeableMemory", "au1"): 30 * GIB,
                     ("DatabaseConnections", "au1"): 300.0, ("VolumeBytesUsed", "auc"): 250 * GIB,
                     ("CPUUtilization", "i-1"): 7.0, ("mem_used_percent", "i-1"): 81.0, ("disk_used_percent", "i-1"): 66.0,
                     ("CPUUtilization", "i-2"): 3.0},
                    agent=[{"MetricName": "mem_used_percent", "Dimensions": [{"Name": "InstanceId", "Value": "i-1"}]},
                           {"MetricName": "disk_used_percent", "Dimensions": [{"Name": "InstanceId", "Value": "i-1"},
                                                                              {"Name": "path", "Value": "/"}]},
                           {"MetricName": "disk_used_percent", "Dimensions": [{"Name": "InstanceId", "Value": "i-1"},
                                                                              {"Name": "path", "Value": "/data"}]}])
        dbs = [db("RDS", "rds1", spec="2 vCPU / 16 GiB", allocated_storage=100),
               db("Aurora", "au1", spec="4 vCPU / 32 GiB", cluster_id="auc"),
               db("Aurora", "au2", spec="", cluster_id="auc"),
               db("EC2", "i-1"), db("EC2", "i-2")]
        tiles = {t["id"]: t for t in ss.aws_collect(FakeAcct(cw), "ap-northeast-2", dbs, ST, now=NOW)}
        r = tiles["rds1"]
        self.assertEqual((r["cpu"], r["mem"], r["conn"]), (42.0, 75.0, 12))          # 메모리: 16 GiB 중 4 GiB 여유
        self.assertEqual((round(r["data"]["pct"]), r["data"]["used"], r["data"]["total"]), (80, 80 * GIB, 100 * GIB))
        self.assertEqual((r["level"], r["lv"]["data"], r["lv"]["mem"], r["lv"]["cpu"]), ("bad", "bad", "warn", "ok"))
        a = tiles["au1"]
        self.assertEqual((a["level"], a["conn"], a["data"]["pct"], a["data"]["used"]), ("bad", 300, None, 250 * GIB))
        self.assertIn("자동으로 늘어나", a["why"]["data_pct"])
        self.assertIn("메모리 크기를 몰라", tiles["au2"]["why"]["mem"])
        self.assertEqual(sum(1 for q in cw.queries if q["MetricName"] == "VolumeBytesUsed"), 1)   # 클러스터당 한 번
        e = tiles["i-1"]
        self.assertEqual((e["cpu"], e["mem"], e["data"]["pct"], e["data"]["path"], e["conn"]), (7.0, 81.0, 66.0, "/data", None))
        self.assertIn("연결 수 지표가 없음", e["why"]["conn"])
        disk_q = [q for q in cw.queries if q["MetricName"] == "disk_used_percent"]
        self.assertEqual([d["Value"] for d in disk_q[0]["Dimensions"] if d["Name"] == "path"], ["/data"])  # / 가 아니라 /data
        e2 = tiles["i-2"]
        self.assertIn("mem_used_percent", e2["why"]["mem"])
        self.assertIn("/data 경로가 없음", e2["why"]["data"])


class AliTest(unittest.TestCase):
    def test_rds_polardb_ecs(self):
        acct = FakeAli({
            "CpuUsage": [{"instanceId": "rm-1", "Average": 95}], "MemoryUsage": [{"instanceId": "rm-1", "Average": 40}],
            "DiskUsage": [{"instanceId": "rm-1", "Average": 50}], "MySQL_ThreadsConnected": [{"instanceId": "rm-1", "Average": 33.6}],
            "ConnectionUsage": [{"instanceId": "rm-pg", "Average": 12}],
            "cluster_cpu_utilization": [{"clusterId": "pc-1", "nodeId": "pi-1", "Average": 20}],
            "cluster_total_connections": [{"clusterId": "pc-1", "nodeId": "pi-1", "Average": 50}],
            "CPUUtilization": [{"instanceId": "i-e", "Average": 10}],
            "diskusage_utilization": [{"instanceId": "i-e", "device": "/dev/vda1", "Average": 30},
                                      {"instanceId": "i-e", "device": "/dev/vdb", "Average": 85}]},
            fail={"cluster_memory_utilization"})
        dbs = [db("AliRDS", "rm-1", allocated_storage=200, cloud="ali"), db("AliRDS", "rm-pg", engine="postgresql", cloud="ali"),
               db("PolarDB", "pi-1", cluster_id="pc-1", cloud="ali"), db("ECS", "i-e", cloud="ali")]
        cluster_of = {"pc-1": {"raw": {"StorageUsed": str(60 * GIB)}}}
        tiles = {t["id"]: t for t in ss.ali_collect(acct, "cn-shanghai", dbs, ST, cluster_of)}
        r = tiles["rm-1"]
        self.assertEqual((r["cpu"], r["mem"], r["conn"], r["level"]), (95.0, 40.0, 34, "bad"))
        self.assertEqual((r["data"]["pct"], r["data"]["used"], r["data"]["total"]), (50.0, 100 * GIB, 200 * GIB))
        pg = tiles["rm-pg"]
        self.assertEqual((pg["conn"], pg["conn_pct"]), (None, 12.0))                      # MySQL 외에는 연결 사용률 %
        p = tiles["pi-1"]
        self.assertEqual((p["cpu"], p["mem"], p["conn"], p["data"]["used"]), (20.0, None, 50, 60 * GIB))
        self.assertIn("cluster_memory_utilization", p["why"]["mem"])                    # 지표 하나가 실패해도 나머지는 보임
        e = tiles["i-e"]
        self.assertEqual((e["data"]["pct"], e["data"]["path"]), (85.0, "/dev/vdb"))      # 마운트 경로가 없으면 가장 높은 장치
        self.assertIn("마운트 경로가 없어", e["why"]["data_pct"])
        self.assertIn("memory_usedutilization", e["why"]["mem"])
        self.assertTrue(all(c[:2] == ("cms", "DescribeMetricLast") for c in acct.calls))
        self.assertEqual(sum(1 for c in acct.calls if c[2] == "CpuUsage"), 1)             # 리전당 지표 한 번 (인스턴스마다 X)

    def test_ecs_mountpoint_and_paging(self):
        pages = [{"Code": "200", "Datapoints": json.dumps([{"instanceId": "i-a", "Average": 5}]), "NextToken": "t2"},
                 {"Code": "200", "Datapoints": [{"instanceId": "i-e", "Average": 70}]}]

        class Paged:
            def call(self, product, region, action, params=None):
                if params["MetricName"] == "CPUUtilization":
                    return pages[1] if params.get("NextToken") == "t2" else pages[0]
                if params["MetricName"] == "diskusage_utilization":
                    return {"Datapoints": [{"instanceId": "i-e", "device": "/dev/vdb", "mountpoint": "/data", "Average": 60},
                                           {"instanceId": "i-e", "device": "/dev/vdc", "mountpoint": "/backup", "Average": 99}]}
                return {"Datapoints": "[]"}
        t = ss.ali_collect(Paged(), "cn-shanghai", [db("ECS", "i-e", cloud="ali")], ST)[0]
        self.assertEqual((t["cpu"], t["data"]["pct"], t["data"]["path"]), (70.0, 60.0, "/data"))


SOAP = """<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><soapenv:Body>{}</soapenv:Body></soapenv:Envelope>"""


class FakeSoap:
    def __init__(self):
        self.calls = []

    def __call__(self, url, body, headers):
        b = body.decode()
        op = b.split("<soapenv:Body><", 1)[1].split(">", 1)[0].split(" ", 1)[0]
        self.calls.append((op, headers.get("Cookie", ""), b))
        if op == "RetrieveServiceContent":
            r = ('<RetrieveServiceContentResponse xmlns="urn:vim25"><returnval>'
                 '<rootFolder type="Folder">group-d1</rootFolder><propertyCollector type="PropertyCollector">propertyCollector</propertyCollector>'
                 '<viewManager type="ViewManager">ViewManager</viewManager><sessionManager type="SessionManager">SessionManager</sessionManager>'
                 '</returnval></RetrieveServiceContentResponse>')
        elif op == "Login":
            return 200, {"Set-Cookie": 'vmware_soap_session="abc"; Path=/; HttpOnly'}, SOAP.format(
                '<LoginResponse xmlns="urn:vim25"><returnval/></LoginResponse>').encode()
        elif op == "CreateContainerView":
            r = '<CreateContainerViewResponse xmlns="urn:vim25"><returnval type="ContainerView">session[1]view</returnval></CreateContainerViewResponse>'
        elif op == "RetrievePropertiesEx":
            r = ('<RetrievePropertiesExResponse xmlns="urn:vim25"><returnval><token>t1</token>'
                 '<objects><obj type="VirtualMachine">vm-1</obj>'
                 '<propSet><name>runtime.powerState</name><val xsi:type="VirtualMachinePowerState">poweredOn</val></propSet>'
                 '<propSet><name>summary.quickStats.overallCpuUsage</name><val xsi:type="xsd:int">1300</val></propSet>'
                 '<propSet><name>summary.runtime.maxCpuUsage</name><val xsi:type="xsd:int">5200</val></propSet>'
                 '<propSet><name>summary.quickStats.guestMemoryUsage</name><val xsi:type="xsd:int">7372</val></propSet>'
                 '<propSet><name>summary.config.memorySizeMB</name><val xsi:type="xsd:int">8192</val></propSet>'
                 '<propSet><name>guest.disk</name><val xsi:type="ArrayOfGuestDiskInfo">'
                 '<GuestDiskInfo><diskPath>/</diskPath><capacity>53687091200</capacity><freeSpace>42949672960</freeSpace></GuestDiskInfo>'
                 '<GuestDiskInfo><diskPath>/data</diskPath><capacity>107374182400</capacity><freeSpace>10737418240</freeSpace></GuestDiskInfo>'
                 '</val></propSet></objects></returnval></RetrievePropertiesExResponse>')
        elif op == "ContinueRetrievePropertiesEx":
            r = ('<ContinueRetrievePropertiesExResponse xmlns="urn:vim25"><returnval>'
                 '<objects><obj type="VirtualMachine">vm-2</obj>'
                 '<propSet><name>runtime.powerState</name><val>poweredOff</val></propSet></objects>'
                 '</returnval></ContinueRetrievePropertiesExResponse>')
        elif op == "Logout":
            r = '<LogoutResponse xmlns="urn:vim25"/>'
        else:
            return 500, {}, SOAP.format('<soapenv:Fault><faultstring>bad op</faultstring></soapenv:Fault>').encode()
        return 200, {}, SOAP.format(r).encode()


class VmTest(unittest.TestCase):
    def setUp(self):
        os.environ["TEST_VC_PW"] = "p<w&d"

    def tearDown(self):
        os.environ.pop("TEST_VC_PW", None)

    def test_vim_soap_and_tiles(self):
        http = FakeSoap()
        c = vmware.VimClient({"host": "https://vc.example/ui", "username": "ro", "password_env": "TEST_VC_PW"}, http=http)
        stats = c.vm_stats()
        self.assertEqual([x[0] for x in http.calls], ["RetrieveServiceContent", "Login", "CreateContainerView",
                                                      "RetrievePropertiesEx", "ContinueRetrievePropertiesEx", "Logout"])
        self.assertIn("<password>p&lt;w&amp;d</password>", http.calls[1][2])              # 비밀번호는 XML 이스케이프
        self.assertEqual(http.calls[2][1], 'vmware_soap_session="abc"')                    # 로그인 뒤 세션 쿠키 사용
        self.assertEqual(stats["vm-1"]["disks"][1], {"path": "/data", "capacity": 100 * GIB, "free": 10 * GIB})
        self.assertEqual(stats["vm-2"]["power"], "poweredOff")
        tiles = {t["id"]: t for t in ss.vm_collect(stats, [db("VM", "vm-1"), db("VM", "vm-2"), db("VM", "vm-3")], ST)}
        t = tiles["vm-1"]
        self.assertEqual((t["cpu"], round(t["mem"]), t["data"]["pct"], t["level"]), (25.0, 90, 90.0, "bad"))
        self.assertIn("활성", t["why"]["mem_note"])
        self.assertEqual(tiles["vm-2"]["level"], "stopped")
        self.assertIn("받지 못함", tiles["vm-3"]["why"]["cpu"])
        self.assertIn("연결 수", t["why"]["conn"])
        no_data = ss.vm_collect({"vm-9": {"power": "poweredOn", "disks": [{"path": "/", "capacity": 1, "free": 1}]}},
                                [db("VM", "vm-9")], ST)[0]
        self.assertIn("/data 가 없음 (/)", no_data["why"]["data"])

    def test_soap_fault_and_no_password(self):
        http = FakeSoap()
        c = vmware.VimClient({"host": "vc", "username": "ro", "password_env": "TEST_VC_PW"}, http=http)
        with self.assertRaises(vmware.VCenterError) as cm:
            c.call("<Nope/>")
        self.assertIn("bad op", str(cm.exception))
        os.environ.pop("TEST_VC_PW")
        with self.assertRaises(vmware.VCenterError):
            vmware.VimClient({"host": "vc", "username": "ro", "password_env": "TEST_VC_PW"}, http=http).vm_stats()


class StatusPageTest(unittest.TestCase):
    """데모 데이터로 화면 확인 (임시 폴더에서 실행)."""

    @classmethod
    def setUpClass(cls):
        cls.cwd = os.getcwd()
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.chdir(cls.tmp.name)
        import app as A
        cls.A = A
        cls.client = A.create_app(demo=True).test_client()
        for _ in range(120):
            if A.svc().ready:
                break
            time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def test_page(self):
        body = self.client.get("/metrics").get_data(as_text=True)
        self.assertIn("<h1>서버 상태", body)
        self.assertIn(">서버 상태</a>", body)                                            # 메뉴 이름
        self.assertNotIn("메트릭 비교", body)                                              # 예전 비교 그래프 없음
        self.assertNotIn('id="cmp"', body)
        tiles = body.count('class="st-tile ')
        self.assertGreaterEqual(tiles, 15)
        for kind in ("RDS", "Aurora", "EC2", "VM", "AliRDS", "PolarDB", "ECS"):
            self.assertIn(f'href="?kind={kind}"', body)
        grid = body.split('id="st">')[1].split('<p class="muted" id="st-empty"')[0]
        tl = re.findall(r'<div class="st-name">([^<]+)</div>.*?data-f="cpu"[^>]*><span class="k">cpu</span><span class="v">([^<]*)</span>', grid, re.S)
        has = [nm for nm, v in tl if v != "-"]
        none = [nm for nm, v in tl if v == "-"]
        self.assertTrue(has and none)
        self.assertEqual([nm for nm, _ in tl], sorted(has, key=str.lower) + sorted(none, key=str.lower))  # 이름순, CPU 없으면 맨 아래
        self.assertIn('id="st-fit"', body)                                                 # 한 화면에 맞추기
        self.assertRegex(grid, r'<span class="v">\d+G</span>')                            # 칸 안 용량은 짧게 (216G)
        self.assertRegex(grid, r'사용 \d+ GiB')                                             # 마우스를 올리면 전체 값
        self.assertIn('data-f="cpu"', body)
        # 비교용 숫자 · 방식 (사용률은 %p, 연결 수 · 용량은 이전 값 대비 %)
        self.assertRegex(grid, r'data-f="cpu" data-u="p" data-n="[\d.]+"')
        self.assertRegex(grid, r'data-f="conn" data-u="r" data-n="\d+"')
        self.assertRegex(grid, r'data-f="data"\s+data-u="r" data-n="[\d.]+"')            # 용량만 있는 칸
        self.assertIn("CHG_PP = 5.0, CHG_REL = 20.0", body)                                # 화면 JS 에 기준 전달
        self.assertIn("st-chg", body)                                                      # 다음 갱신까지 남는 표시
        self.assertIn("5%p 이상", body)
        self.assertIn(">주황</span>", body)                                                 # 경고는 주황 (노랑은 '바뀐 칸' 표시)
        self.assertNotIn("초록으로 깜박", body)
        self.assertIn("1분마다", body)
        self.assertIn("/api/server-status", body)
        self.assertIn('id="st-auto"', body)                                                # 자동 갱신 켜기/끄기 버튼
        self.assertIn("자동 갱신 끄기", body)
        self.assertIn('localStorage.getItem(KEY) !== "off"', body)                         # 선택 기억, 기본 켜짐
        self.assertIn("<span class=\"k\">cpu</span>", body)
        self.assertIn("<span class=\"k\">conn</span>", body)
        self.assertIn("st-stopped", body)                                                  # 꺼진 VM
        issue = self.client.get("/metrics?lv=issue").get_data(as_text=True)
        self.assertLess(issue.count('class="st-tile '), tiles)
        self.assertNotIn("st-ok", issue.split('id="st"')[1])
        vm = self.client.get("/metrics?kind=VM").get_data(as_text=True)
        self.assertEqual(vm.count('class="st-tile '), 6)
        self.assertIn("/data 사용", vm)

    def test_refresh_api(self):
        r = self.client.get("/api/server-status?kind=VM")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertEqual(j["count"], 6)
        self.assertEqual(j["html"].count('class="st-tile '), 6)
        self.assertEqual(j["html"].count('data-f="'), 24)                                   # 타일마다 네 칸
        self.assertEqual(j["html"].count('data-u="'), 24)                                   # 갱신 때도 비교용 값
        self.assertNotIn("<html", j["html"])                                                # 타일만 (페이지 전체 X)
        self.assertEqual(j["total"], 6)
        self.assertTrue(j["at"][:4].isdigit())
        page = self.client.get("/metrics?kind=VM").get_data(as_text=True)
        tiles_page = page.split('id="st">')[1].split('<p class="muted" id="st-empty"')[0]
        self.assertEqual(re.findall(r'data-key="([^"]+)"', tiles_page), re.findall(r'data-key="([^"]+)"', j["html"]))
        issue = self.client.get("/api/server-status?lv=issue").get_json()
        self.assertTrue(all(c in ("st-bad", "st-warn") for c in re.findall(r'class="st-tile (st-\w+)"', issue["html"])))

    def test_dashboard_card(self):
        self.A.svc().server_status(max_age=0)
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn('<div class="card-label">서버 상태</div>', body)
        self.assertIn("lv=issue", body)
        self.assertRegex(body, r"빨강 \d+ · 주황 \d+")
