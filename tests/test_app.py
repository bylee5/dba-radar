"""화면 전체 점검 (데모 데이터: AWS · 알리바바 · VMware 가짜 응답).

임시 폴더에서 실행해 실제 data/ (이력 DB · 접속 검사 결과) 에는 쓰지 않는다.
"""
import html
import os
import re
import tempfile
import time
import unittest

from tests import ROOT

PAGES = ["/", "/inventory", "/inventory?cols=all", "/inventory?kind=selfhosted", "/inventory?kind=managed",
         "/replication", "/replication?src=dms", "/replication?src=dts", "/network", "/versions", "/changes",
         "/recommendations", "/domains", "/maintenance", "/tags", "/events", "/logs", "/s3", "/lambda", "/elb", "/metrics"]


def text(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub("<[^>]+>", " ", s))).strip()


class DemoAppTest(unittest.TestCase):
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

    def get(self, url):
        r = self.client.get(url)
        return r.status_code, r.get_data(as_text=True)

    def test_writes_only_to_temp_folder(self):
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "data", "history-demo.db")))
        self.assertNotEqual(os.path.abspath(self.tmp.name), os.path.abspath(ROOT))

    def test_all_pages_with_every_cloud_filter(self):
        for url in PAGES:
            for cloud in ("", "aws", "ali", "vm"):
                u = url + (("&" if "?" in url else "?") + "cloud=" + cloud if cloud else "")
                with self.subTest(url=u):
                    code, body = self.get(u)
                    self.assertEqual(code, 200, body[-500:])

    def test_old_addresses_redirect_to_replication(self):
        r = self.client.get("/dms?account=x")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/replication", r.headers["Location"])
        self.assertIn("src=dms", r.headers["Location"])
        self.assertIn("src=dts", self.client.get("/dts").headers["Location"])

    def test_menu(self):
        _, body = self.get("/")
        nav = text(re.findall(r"<nav>(.*?)</nav>", body, re.S)[0])
        self.assertIn("데이터 복제", nav)
        self.assertIn("DB 로그", nav)
        self.assertNotIn("DMS", nav)
        self.assertNotIn("DTS", nav)

    def test_load_balancer_naming(self):
        _, body = self.get("/")
        nav = text(re.findall(r"<nav>(.*?)</nav>", body, re.S)[0])
        self.assertIn("로드밸런서", nav)
        self.assertNotIn("ELB", nav)
        _, body = self.get("/elb")
        self.assertRegex(body, r'<h1><span class="term[^"]*" title="AWS: ELB[^"]*">로드밸런서</span>')
        _, body = self.get("/inventory?cols=network")
        head = text(body.split('id="inv"')[1].split("</thead>")[0])
        self.assertIn("로드밸런서", head)
        self.assertNotIn("ELB", head)

    def test_replication_shows_both_and_filters(self):
        _, body = self.get("/replication")
        sects = [text(x) for x in re.findall(r'<h2 class="sect">(.*?)</h2>', body, re.S)]
        self.assertTrue(sects[0].startswith("AWS DMS") and sects[1].startswith("알리바바 DTS"), sects)
        _, body = self.get("/replication?src=dts")
        self.assertEqual(len(re.findall(r'<h2 class="sect">', body)), 1)
        _, body = self.get("/replication?cloud=ali")
        self.assertNotIn("AWS DMS", text(body))

    def test_cloud_filter_splits_inventory(self):
        kinds = {}
        for cloud in ("aws", "ali", "vm"):
            _, body = self.get("/inventory?cloud=" + cloud)
            kinds[cloud] = set(re.findall(r'class="kind k-(\w+)', body.split("<tbody>")[1]))
        self.assertTrue(kinds["aws"] and kinds["aws"] <= {"rds", "aurora", "docdb", "ec2", "neptune"}, kinds["aws"])
        self.assertTrue(kinds["ali"] and kinds["ali"] <= {"alirds", "polardb", "alimongo", "ecs"}, kinds["ali"])
        self.assertEqual(kinds["vm"], {"vm"})

    def test_unified_terms_with_tooltips(self):
        _, body = self.get("/inventory?cols=all")
        head = body.split('id="inv"')[1].split("</thead>")[0]
        for t in ("인스턴스 사양", "접근 허용 규칙", "다중 AZ (HA)", "엔드포인트", "약정"):
            self.assertIn(t, text(head))
        self.assertRegex(head, r'class="term[^"]*" title="AWS: 보안그룹[^"]*알리바바: IP 화이트리스트')

    def test_status_unified(self):
        _, body = self.get("/inventory")
        badges = set(re.findall(r'<span class="badge \w+"(?: title="원래 상태: ([^"]+)")?>([^<]+)</span>', body))
        self.assertIn(("available", "실행 중"), badges)
        self.assertFalse({t for _, t in badges} & {"available", "running", "Running"})

    def test_not_applicable_for_alibaba_and_vm(self):
        _, body = self.get("/inventory?cloud=ali")
        self.assertIn(">해당 없음<", body)
        _, body = self.get("/domains")
        self.assertIn("k-ali", body)                                        # PrivateZone 으로 알리바바 DB 도 내부 도메인 대상
        _, body = self.get("/logs")
        self.assertIn('id="ali-logs"', body)                                # 알리바바 DB 로그 (API)
        nolog = body.split('id="nolog"')[1] if 'id="nolog"' in body else ""
        self.assertNotIn("k-ali", nolog)                                    # '로그 미수집' 목록에는 알리바바 없음

    def test_no_redis_anywhere(self):
        _, body = self.get("/inventory")
        self.assertNotIn("redis", body.lower().split("<tbody>")[1])


if __name__ == "__main__":
    unittest.main()
