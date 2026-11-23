"""상세 화면 · API · 접속 검사 · 인증 (데모 데이터, 임시 폴더)."""
import html
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from tests import ROOT  # noqa: F401


class DetailAppTest(unittest.TestCase):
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
        cls.snap = A.svc().snapshot()

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def get(self, url):
        r = self.client.get(url)
        return r.status_code, r.get_data(as_text=True)

    def first(self, **cond):
        return next(d for d in self.snap["dbs"] if all(d.get(k) == v for k, v in cond.items()))

    # ------------------------------------------------------------ DB 상세
    def test_db_detail_for_every_kind(self):
        seen = set()
        for d in self.snap["dbs"]:
            if d["kind"] in seen:
                continue
            seen.add(d["kind"])
            with self.subTest(kind=d["kind"]):
                code, body = self.get("/db?key=" + d["key"])
                self.assertEqual(code, 200, body[-500:])
                self.assertIn(html.escape(d["label"]), body)
        self.assertTrue({"RDS", "Aurora", "EC2", "VM", "AliRDS", "ECS"} <= seen, seen)

    def test_db_detail_unknown_key(self):
        self.assertEqual(self.get("/db?key=nope")[0], 404)

    def test_metrics_api(self):
        d = self.first(kind="RDS")
        code, body = self.get(f"/api/metrics?key={d['key']}&hours=6")
        self.assertEqual(code, 200)
        self.assertIsInstance(json.loads(body), dict)
        ali = self.first(kind="AliRDS")
        data = json.loads(self.get(f"/api/metrics?key={ali['key']}")[1])
        self.assertEqual(data["charts"], [])               # 알리바바는 CloudWatch 지표 없음 → 안내 문구
        self.assertTrue(data["notes"])

    # ------------------------------------------------------------ 데이터 복제 상세
    def test_dms_task_and_instance(self):
        task = next(x for x in self.snap["dms"] if x["kind"] == "task")
        code, body = self.get(f"/dms/task?acct={task['account']}&rgn={task['region']}&arn={task['arn']}")
        self.assertEqual(code, 200, body[-500:])
        self.assertIn("데이터 복제 · DMS", body)
        inst = self.snap["dms_instances"][0]
        code, _ = self.get(f"/dms/instance?acct={inst['account']}&rgn={inst['region']}&id={inst['id']}")
        self.assertEqual(code, 200)
        self.assertEqual(self.get("/dms/task")[0], 400)

    def test_dms_apis(self):
        task = next(x for x in self.snap["dms"] if x["kind"] == "task")
        inst = self.snap["dms_instances"][0]
        for url in (f"/api/dms-metrics?acct={inst['account']}&rgn={inst['region']}&id={inst['id']}&hours=6",
                    f"/api/dms-log-errors?acct={task['account']}&rgn={task['region']}&group=dms-tasks-{inst['id']}"):
            with self.subTest(url=url):
                code, body = self.get(url)
                self.assertEqual(code, 200, body[-300:])
                self.assertIsInstance(json.loads(body), dict)
        self.assertEqual(self.get("/api/dms-metrics?acct=x&rgn=y&id=z")[0], 404)
        self.assertEqual(self.get("/api/dms-log-errors")[0], 400)

    # ------------------------------------------------------------ 로그
    def test_log_view(self):
        g = self.snap["logs"][0]
        code, body = self.get(f"/logs/view?acct={g['account']}&rgn={g['region']}&group={g['name']}&minutes=60")
        self.assertEqual(code, 200, body[-500:])
        self.assertEqual(self.get("/logs/view")[0], 400)

    # ------------------------------------------------------------ 접속 검사
    def test_network_targets_and_agent(self):
        code, body = self.get("/network/targets.json")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertTrue(data["targets"])
        self.assertTrue(all("port" in t for t in data["targets"]))
        code, body = self.get("/network/agent/netcheck_agent.py")
        self.assertEqual(code, 200)
        self.assertEqual(self.get("/network/agent/evil.sh")[0], 404)

    def test_netcheck_api_needs_token(self):
        self.assertIn(self.client.get("/api/netcheck/targets").status_code, (401, 403, 404))

    # ------------------------------------------------------------ 기타
    def test_refresh_redirects_only_inside_site(self):
        with mock.patch.object(self.A.svc(), "request_refresh") as rr:
            r = self.client.post("/refresh", data={"next": "/inventory"})
            self.assertEqual((r.status_code, r.headers["Location"].endswith("/inventory")), (302, True))
            r = self.client.post("/refresh", data={"next": "https://evil.example"})
            self.assertNotIn("evil", r.headers["Location"])
            self.assertEqual(rr.call_count, 2)

    def test_basic_auth(self):
        with mock.patch.dict(os.environ, {"DBARADAR_BASIC_AUTH": "u:p"}):
            self.assertEqual(self.client.get("/").status_code, 401)
            import base64
            ok = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
            self.assertEqual(self.client.get("/", headers=ok).status_code, 200)

    def test_template_filters(self):
        f = self.A.app.jinja_env.filters
        self.assertEqual(f["bytes"](1536), "1.5 KB")
        self.assertEqual(f["yn"](True), "예")
        self.assertIn("~", f["window"]("fri:16:16-fri:16:46"))
        g = self.A.app.jinja_env.globals
        self.assertEqual(g["status_class"]("available"), "ok")
        self.assertEqual(g["status_class"]("failed"), "bad")
        self.assertIn('title="AWS: 보안그룹', str(g["term"]("acl")))


if __name__ == "__main__":
    unittest.main()
