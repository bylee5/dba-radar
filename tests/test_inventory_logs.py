"""DB 인벤토리: 로그 링크 · '오류' 링크 (DMS 표와 같은 방식, 엔진별 오류 필터)."""
import json
import os
import re
import tempfile
import time
import unittest
from urllib.parse import parse_qs, urlsplit

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.notify import logs_attach


def lg(name, t):
    return {"name": name, "log_type": t}


class LogLinksTest(unittest.TestCase):
    def test_mysql_order_and_error_filter(self):
        d = db(kind="RDS", ident="m", engine="mysql", log_groups=[lg("/aws/rds/instance/m/general", "general"),
                                                                  lg("/aws/rds/instance/m/slowquery", "slowquery"),
                                                                  lg("/aws/rds/instance/m/error", "error")])
        ll = logs_attach.log_links(d, snap([d]))
        self.assertEqual([g["type"] for g in ll["groups"]], ["error", "slowquery", "general"])   # 오류 → 슬로 → 나머지
        self.assertEqual(ll["errors"], [{"group": "/aws/rds/instance/m/error", "stream": None, "pattern": logs_attach.MYSQL_ERR}])

    def test_engines(self):
        cases = [("oracle-se2", "alert", logs_attach.ORACLE_ERR), ("postgres", "postgresql", logs_attach.PG_ERR),
                 ("sqlserver-se", "error", logs_attach.MSSQL_ERR)]
        for engine, t, pattern in cases:
            d = db(kind="RDS", ident="x", engine=engine, log_groups=[lg(f"/aws/rds/instance/x/{t}", t)])
            with self.subTest(engine=engine):
                self.assertEqual(logs_attach.log_links(d, snap([d]))["errors"][0]["pattern"], pattern)
        d = db(kind="DocDB", ident="c", engine="docdb", role="cluster", log_groups=[lg("/aws/docdb/c/profiler", "profiler")])
        self.assertEqual(logs_attach.log_links(d, snap([d]))["errors"], [])                     # DocDB 는 오류 로그 없음

    def test_aurora_member_uses_own_stream(self):
        cl = db(kind="Aurora", ident="c1", role="cluster", engine="aurora-mysql",
                log_groups=[lg("/aws/rds/cluster/c1/error", "error"), lg("/aws/rds/cluster/c1/slowquery", "slowquery")])
        m = db(kind="Aurora", ident="c1-2", cluster_id="c1", engine="aurora-mysql", log_groups=[])
        ll = logs_attach.log_links(m, snap([cl, m]))
        self.assertEqual({g["stream"] for g in ll["groups"]}, {"c1-2"})
        self.assertEqual(ll["errors"][0]["stream"], "c1-2")
        self.assertEqual({g["stream"] for g in logs_attach.log_links(cl, snap([cl, m]))["groups"]}, {None})  # 클러스터 행은 전체


class InventoryPageTest(unittest.TestCase):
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

    def test_links_in_inventory(self):
        body = self.client.get("/inventory").get_data(as_text=True)
        self.assertIn('class="db-err-link"', body)
        self.assertIn("db-err-count", body)
        link = re.search(r'<a href="(/logs/view\?[^"]+)"\s+title="[^"]*— 최근 1시간"', body)
        self.assertTrue(link, "로그 그룹 링크가 없음")
        q = parse_qs(urlsplit(link.group(1).replace("&amp;", "&")).query)
        self.assertEqual(q["minutes"], ["60"])
        err = re.search(r'<a href="(/logs/view\?[^"]+)"\s+class="db-err-link"', body)
        q = parse_qs(urlsplit(err.group(1).replace("&amp;", "&")).query)
        self.assertEqual(q["minutes"], ["1440"])
        self.assertTrue(q["q"][0])                                                               # 엔진별 오류 필터

    def test_error_count_api(self):
        with_err = [d for d in self.snap["dbs"] if logs_attach.log_links(d, self.snap)["errors"]]
        self.assertTrue(with_err, "데모에 오류 로그 그룹이 연결된 DB 가 없음")
        r = self.client.get("/api/db-log-errors?key=" + with_err[0]["key"])
        self.assertEqual(r.status_code, 200)
        data = json.loads(r.get_data(as_text=True))
        self.assertIn("count", data)
        no_logs = next(d for d in self.snap["dbs"] if not logs_attach.log_links(d, self.snap)["errors"])
        self.assertTrue(json.loads(self.client.get("/api/db-log-errors?key=" + no_logs["key"]).get_data(as_text=True))["missing"])
        self.assertEqual(self.client.get("/api/db-log-errors?key=nope").status_code, 404)

    def test_warm_fills_cache(self):
        from dbaradar.web.views import inventory
        n = inventory.warm_db_log_errors()                                                   # 수집 후 백그라운드에서 실행되는 것
        self.assertGreater(n, 0)
        d = next(d for d in self.snap["dbs"] if logs_attach.log_links(d, self.snap)["errors"])
        self.assertIsNotNone(inventory.DB_ERR_CACHE.peek(("db-log-err", d["key"])))          # 화면은 저장된 값을 바로 사용

    def test_detail_page_links(self):
        d = next(d for d in self.snap["dbs"] if logs_attach.log_links(d, self.snap)["errors"])
        body = self.client.get("/db?key=" + d["key"]).get_data(as_text=True)
        self.assertIn('id="detail-err-link"', body)
        self.assertIn("최근 1시간:", body)
        self.assertIn("<th>로그 클래스</th>", body)                                            # 로그 클래스 (인스턴스 사양 아님)
        self.assertIn(">바로 보기<", body)
        data = json.loads(self.client.get("/api/db-log-errors?key=" + d["key"]).get_data(as_text=True))
        self.assertIsInstance(data.get("recent"), list)                                        # 최근 오류 줄
        self.assertLessEqual(len(data["recent"]), 5)

    def test_detail_aurora_member_stream(self):
        m = next((d for d in self.snap["dbs"] if d.get("cluster_id") and logs_attach.log_links(d, self.snap)["groups"]), None)
        if not m:
            self.skipTest("데모에 로그 그룹이 있는 클러스터 멤버 없음")
        body = self.client.get("/db?key=" + m["key"]).get_data(as_text=True)
        self.assertIn("이 인스턴스(" + m["id"] + ")의 로그만", body)
        self.assertIn("stream=" + m["id"], body.replace("&amp;", "&"))

    def test_detail_alibaba_has_no_links(self):
        ali = next(d for d in self.snap["dbs"] if d.get("cloud") == "ali")
        body = self.client.get("/db?key=" + ali["key"]).get_data(as_text=True)
        self.assertNotIn('id="detail-err-link"', body)

    def test_alibaba_links_and_vm_unchanged(self):
        body = self.client.get("/inventory?cloud=ali").get_data(as_text=True)
        self.assertIn('class="db-err-link"', body)                          # 알리바바 RDS: DB 로그 API
        self.assertIn("/logs/ali?", body.replace("&amp;", "&"))
        self.assertIn(">해당 없음<", body)                                   # ECS 설치형은 로그 없음
        body = self.client.get("/inventory?cloud=vm").get_data(as_text=True)
        self.assertNotIn('class="db-err-link"', body)


    def test_column_order(self):
        """기본 보기: 로그 내보내기 · 백업 보관이 앞, 스토리지 · 게스트 OS 는 뒤."""
        body = self.client.get("/inventory").get_data(as_text=True)
        head = re.search(r"<thead>(.*?)</thead>", body, re.S).group(1)
        names = [re.sub(r"<[^>]+>", "", h).strip() for h in re.findall(r"<th[^>]*>(.*?)</th>", head, re.S)]
        idx = {n: i for i, n in enumerate(names)}
        self.assertLess(idx["로그 내보내기"], idx["포트"])
        self.assertLess(idx["백업 보관(일)"], idx["포트"])
        self.assertLess(idx["로그 내보내기"], idx["백업 보관(일)"])
        self.assertEqual(names[-2:], ["스토리지", "게스트 OS"], names)

    def test_column_counts_match(self):
        """모든 컬럼 묶음에서 제목 칸 수와 각 행의 칸 수가 같아야 한다."""
        for cols in ("basic", "network", "config", "storage", "monitor", "backup", "all"):
            for cloud in ("", "aws", "ali", "vm"):
                with self.subTest(cols=cols, cloud=cloud):
                    body = self.client.get(f"/inventory?cols={cols}&cloud={cloud}").get_data(as_text=True)
                    table = re.search(r'<table class="grid sortable inv" id="inv">(.*?)</table>', body, re.S).group(1)
                    head, rows = table.split("</thead>")
                    n = len(re.findall(r"<th[\s>]", head))
                    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", rows, re.S):
                        self.assertEqual(len(re.findall(r"<td[\s>]", tr)), n)


if __name__ == "__main__":
    unittest.main()

