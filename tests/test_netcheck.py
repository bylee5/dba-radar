"""접속 검사: 보안그룹 · 화이트리스트 규칙 평가, 기본 포트, 경로 판단."""
import ipaddress
import unittest

from tests import ROOT  # noqa: F401
from dbaradar import netcheck

NET = ipaddress.ip_network


def rule(frm, to, cidrs=(), refs=(), proto="tcp"):
    return {"proto": proto, "from": frm, "to": to, "port_text": f"TCP {frm}", "cidrs": list(cidrs),
            "prefix_lists": [], "sg_refs": list(refs), "cidr_desc": {}}


SG = {("a", "r", "sg-1"): {"name": "db", "rules": [rule(3306, 3306, ["10.0.0.0/16"]), rule(5432, 5432, refs=["sg-app"])]},
      ("a", "r", "wl:rm-1"): {"name": "RDS IP 화이트리스트", "rules": [rule(3306, 3306, ["0.0.0.0/0"])]}}


class SgAllowsTest(unittest.TestCase):
    def test_cidr_allowed(self):
        r = netcheck.sg_allows(SG, "a", "r", ["sg-1"], 3306, [NET("10.0.5.5/32")])
        self.assertEqual(r["result"], "yes")

    def test_cidr_not_allowed(self):
        self.assertEqual(netcheck.sg_allows(SG, "a", "r", ["sg-1"], 3306, [NET("192.168.0.1/32")])["result"], "no")

    def test_other_port(self):
        self.assertEqual(netcheck.sg_allows(SG, "a", "r", ["sg-1"], 1433, [NET("10.0.5.5/32")])["result"], "no")

    def test_source_security_group(self):
        r = netcheck.sg_allows(SG, "a", "r", ["sg-1"], 5432, [], src_sgs=["sg-app"])
        self.assertEqual(r["result"], "yes")

    def test_no_data(self):
        self.assertEqual(netcheck.sg_allows(SG, "a", "r", ["sg-x"], 3306, [NET("10.0.0.1/32")])["result"], "nodata")

    def test_alibaba_whitelist_as_rule(self):
        self.assertEqual(netcheck.sg_allows(SG, "a", "r", ["wl:rm-1"], 3306, [NET("8.8.8.8/32")])["result"], "yes")


class PortTest(unittest.TestCase):
    def test_guess_port(self):
        self.assertEqual(netcheck.guess_port({"port": "3307"}), 3307)
        self.assertEqual(netcheck.guess_port({"engine": "postgres"}), 5432)
        self.assertEqual(netcheck.guess_port({"engine": "sqlserver-se"}), 1433)
        self.assertIsNone(netcheck.guess_port({"engine": "redis"}))   # Redis 는 다루지 않음

    def test_db_ports_without_redis(self):
        self.assertNotIn(6379, netcheck.DB_PORTS)


class PathTest(unittest.TestCase):
    def test_ecs_location_paths(self):
        loc = {"type": "ecs", "vpc_id": "vpc-1", "region": "cn-shanghai"}
        same = {"cloud": "ali", "vpc_id": "vpc-1", "region": "cn-shanghai", "kind": "AliRDS"}
        other = {"cloud": "ali", "vpc_id": "vpc-2", "region": "cn-shanghai", "kind": "AliRDS"}
        aws = {"vpc_id": "vpc-9", "region": "ap-northeast-2", "kind": "RDS"}
        self.assertEqual(netcheck.path_of(loc, same)[0], "ok")
        self.assertIn("다른 VPC", netcheck.path_of(loc, other)[1])
        self.assertIn("AWS", netcheck.path_of(loc, aws)[1])


if __name__ == "__main__":
    unittest.main()
