"""VMware VM: 주소 처리, 포트 탐지(MySQL 인사 패킷 · SQL Server PRELOGIN), 엔진 판단, 포트로 DB 서버 찾기."""
import os
import tempfile
import time
import unittest

from tests import ROOT  # noqa: F401
from dbaradar import vmware


class HostTest(unittest.TestCase):
    def test_browser_url_is_reduced_to_host(self):
        for h, want in (("https://10.0.0.1/ui", "10.0.0.1"), ("vc.local", "vc.local"),
                        ("https://vc.local:8443/ui/", "vc.local:8443"), ("http://vc.local/", "vc.local")):
            self.assertEqual(vmware.VCenterClient({"host": h}).host, want, h)


class BannerTest(unittest.TestCase):
    def test_mysql(self):
        self.assertEqual(vmware._parse_mysql_banner("8.0.35-log"), ("mysql", "8.0.35"))

    def test_mariadb_with_compat_prefix(self):
        self.assertEqual(vmware._parse_mysql_banner("5.5.5-10.11.19-MariaDB"), ("mariadb", "10.11.19"))
        self.assertEqual(vmware._parse_mysql_banner("12.3.2-MariaDB-log"), ("mariadb", "12.3.2"))


class FakeSock:
    def __init__(self, data: bytes):
        self.data, self.sent = data, b""

    def settimeout(self, t):
        pass

    def sendall(self, b):
        self.sent += b

    def recv(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out


def prelogin_response(major, minor, build):
    payload = bytes([0x00, 0x00, 0x06, 0x00, 0x06, 0xFF, major, minor]) + build.to_bytes(2, "big") + b"\x00\x00"
    return bytes([0x04, 0x01]) + (8 + len(payload)).to_bytes(2, "big") + b"\x00\x00\x01\x00" + payload


class MssqlTest(unittest.TestCase):
    def test_prelogin_packet_shape(self):
        self.assertEqual(len(vmware._TDS_PRELOGIN), 26)
        self.assertEqual(vmware._TDS_PRELOGIN[0], 0x12)

    def test_version_from_response(self):
        s = FakeSock(prelogin_response(15, 0, 4188))
        self.assertEqual(vmware._mssql_version(s), "15.0.4188")
        self.assertEqual(s.sent, vmware._TDS_PRELOGIN)

    def test_not_sql_server(self):
        self.assertEqual(vmware._mssql_version(FakeSock(b"HTTP/1.1 400 Bad Request\r\n\r\n")), "")


def raw_vm(vm, name, ip="10.0.0.1", power="POWERED_ON", by=("이름",), tools=True):
    return {"vm": vm, "name": name, "power_state": power, "_info": {}, "_tags": {},
            "_ident": {"ip_address": ip, "full_name": {"default_message": "Rocky Linux"}} if tools else {},
            "datacenter": "DC", "cluster": "CL", "host": "esx1", "_by": list(by)}


class ToRowsTest(unittest.TestCase):
    VC = {"name": "vc", "host": "vc.local"}

    def rows(self, raw, probe):
        return {r["name"]: r for r in vmware.to_rows(self.VC, raw, (lambda ip: probe[ip]) if probe is not None else None)}

    def test_banner_confirms_engine_and_version(self):
        r = self.rows([raw_vm("vm-1", "app-db", "10.0.0.1")], {"10.0.0.1": {"open": [3306], "banner": "8.4.9", "mssql": ""}})["app-db"]
        self.assertEqual((r["engine"], r["engine_version"], r["port"]), ("mysql", "8.4.9", "3306"))
        self.assertEqual(r["engine_source"], "포트 3306 인사 패킷")
        self.assertEqual(r["os"], "Rocky Linux")

    def test_prelogin_confirms_sql_server(self):
        r = self.rows([raw_vm("vm-1", "erp-db")], {"10.0.0.1": {"open": [1433], "banner": "", "mssql": "15.0.4188"}})["erp-db"]
        self.assertEqual((r["engine"], r["engine_version"], r["port"]), ("sqlserver", "15.0.4188", "1433"))

    def test_open_port_only_is_a_guess(self):
        r = self.rows([raw_vm("vm-1", "log-db")], {"10.0.0.1": {"open": [27017], "banner": "", "mssql": ""}})["log-db"]
        self.assertEqual((r["engine"], r["port"]), ("mongodb", "27017"))
        self.assertIn("열림", r["engine_source"])

    def test_open_port_beats_name_guess(self):
        # 이름은 mysql 이지만 27017 만 열려 있으면 mongodb
        r = self.rows([raw_vm("vm-1", "test-mysql-02")], {"10.0.0.1": {"open": [27017], "banner": "", "mssql": ""}})["test-mysql-02"]
        self.assertEqual(r["engine"], "mongodb")

    def test_several_open_ports_listed(self):
        r = self.rows([raw_vm("vm-1", "smart-db")], {"10.0.0.1": {"open": [3306, 27017], "banner": "8.0.1", "mssql": ""}})["smart-db"]
        self.assertEqual(r["engine"], "mysql")
        self.assertEqual([(x["engine"], x["port"]) for x in r["extra_engines"]], [("mongodb", "27017")])

    def test_no_port_answer(self):
        r = self.rows([raw_vm("vm-1", "stat-db")], {"10.0.0.1": {"open": [], "banner": "", "mssql": ""}})["stat-db"]
        self.assertEqual(r["engine"], "unknown")
        self.assertIn("응답 없음", r["match"])

    def test_stopped_vm_is_not_probed(self):
        r = self.rows([raw_vm("vm-1", "old-db", power="POWERED_OFF")], {})["old-db"]
        self.assertEqual(r["status"], "stopped")

    def test_override_wins(self):
        vc = {**self.VC, "overrides": {"odd-db": {"engine": "oracle", "version": "19c", "port": 1522}}}
        r = vmware.to_rows(vc, [raw_vm("vm-1", "odd-db")], None)[0]
        self.assertEqual((r["engine"], r["engine_version"], r["port"], r["engine_source"]), ("oracle", "19c", "1522", "설정"))

    def test_detect_by(self):
        rows = self.rows([raw_vm("vm-1", "a-db"), raw_vm("vm-2", "web", "10.0.0.2", by=("포트",))],
                         {"10.0.0.1": {"open": [3306], "banner": "", "mssql": ""},
                          "10.0.0.2": {"open": [5432], "banner": "", "mssql": ""}})
        self.assertEqual(rows["a-db"]["detect_by"], "이름")
        self.assertEqual(rows["web"]["detect_by"], "포트")
        self.assertEqual(rows["web"]["engine"], "postgresql")


class FakeApi:
    legacy = True  # 태그 조회 생략

    def __init__(self, vms, ips):
        self.vms, self.ips = vms, ips

    def get(self, path, **params):
        if path == "/vcenter/vm":
            return [] if params else self.vms
        if path in ("/vcenter/datacenter", "/vcenter/cluster", "/vcenter/host"):
            return []
        if path.endswith("/guest/identity"):
            ip = self.ips.get(path.split("/")[3])
            return {"ip_address": ip} if ip else {}
        return {}


class FetchTest(unittest.TestCase):
    VMS = [{"vm": "vm-1", "name": "erp-db", "power_state": "POWERED_ON"},
           {"vm": "vm-2", "name": "web-01", "power_state": "POWERED_ON"},     # 포트 열림 → 추가
           {"vm": "vm-3", "name": "app-01", "power_state": "POWERED_ON"},     # 포트 닫힘 → 제외
           {"vm": "vm-4", "name": "old-01", "power_state": "POWERED_OFF"},    # 꺼짐 · 예전에 열려 있었음 → 유지
           {"vm": "vm-5", "name": "skip-db", "power_state": "POWERED_ON"}]    # 제외 패턴
    IPS = {"vm-1": "10.0.0.1", "vm-2": "10.0.0.2", "vm-3": "10.0.0.3"}

    def test_name_only(self):
        got = vmware.fetch(FakeApi(self.VMS, self.IPS), {"name_patterns": ["*db*"], "exclude_name_patterns": ["skip-*"]})
        self.assertEqual([v["name"] for v in got], ["erp-db"])

    def test_name_or_port(self):
        open_ports = {"10.0.0.2": [5432], "10.0.0.3": []}
        got = vmware.fetch(FakeApi(self.VMS, self.IPS), {"name_patterns": ["*db*"], "exclude_name_patterns": ["skip-*"]},
                           port_check=lambda ip: {"open": open_ports.get(ip, [])}, seen={"vm-4": [3306]})
        by = {v["name"]: v["_by"][0] for v in got}
        self.assertEqual(by, {"erp-db": "이름", "web-01": "포트", "old-01": "포트(마지막 확인)"})


class ProbeCacheTest(unittest.TestCase):
    def setUp(self):
        vmware._PROBE_CACHE.clear()

    def tearDown(self):
        vmware._PROBE_CACHE.clear()

    def test_removed_port_is_ignored_in_cache(self):
        vmware._PROBE_CACHE["10.9.9.9"] = (time.time(), {"open": [3306, 6379], "banner": "", "mssql": ""})
        r = vmware.probe("10.9.9.9", [3306, 5432], timeout=0.1, cache_hours=24)
        self.assertEqual(r["open"], [3306])

    def test_cache_file_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            vc = {"probe": {"cache_file": os.path.join(d, "p.json")}}
            vmware._PROBE_CACHE["10.1.1.1"] = (time.time(), {"open": [1433], "banner": "", "mssql": "15.0.1"})
            vmware._save_cache(vc, {"vm-9": [1433]})
            vmware._PROBE_CACHE.clear()
            self.assertEqual(vmware._load_cache(vc), {"vm-9": [1433]})
            self.assertEqual(vmware._PROBE_CACHE["10.1.1.1"][1]["mssql"], "15.0.1")

    def test_default_ports_exclude_redis(self):
        self.assertNotIn(6379, vmware.PORT_ENGINE)


if __name__ == "__main__":
    unittest.main()
