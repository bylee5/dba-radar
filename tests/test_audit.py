"""감사 로그: 저장 · 비밀값 가리기 · 보관 기간 · 화면 / CSV · 요청 기록 (데모 앱, 임시 폴더)."""
import os
import tempfile
import time
import unittest
from unittest import mock

from werkzeug.datastructures import MultiDict

from tests import ROOT  # noqa: F401
from dbaradar.audit import AuditLog, mask_form


class MaskFormTest(unittest.TestCase):
    def test_secrets_hidden_and_plain_values_kept(self):
        s = mask_form(MultiDict([("csrf", "abc"), ("r0_webhook_env", "SLACK_X"), ("slack_token", "xoxb-1"),
                                 ("base_url", "https://x"), ("api_key", "k"), ("password", ""),
                                 ("key", "db1|cpu"), ("route", "dba"), ("hours", "24")]))
        for secret in ("abc", "SLACK_X", "xoxb-1", "https://x", "=k"):
            self.assertNotIn(secret, s)
        self.assertIn("csrf=***", s)
        self.assertIn("password=", s)  # 빈 값은 빈 값 그대로
        self.assertNotIn("password=***", s)
        self.assertIn("key=db1|cpu", s)  # 음소거 key 는 비밀이 아님
        self.assertIn("route=dba", s)
        self.assertIn("hours=24", s)

    def test_long_values_and_newlines(self):
        s = mask_form({"title": "a\nb" + "x" * 500})
        self.assertNotIn("\n", s)
        self.assertLess(len(s), 260)
        self.assertTrue(s.endswith("…"))

    def test_repeated_keys(self):
        self.assertEqual(mask_form(MultiDict([("accounts", "a"), ("accounts", "b")])), "accounts=a · accounts=b")


class AuditLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self.tmp.name, "sub", "audit.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_query_and_summary(self):
        a = AuditLog(self.path)
        now = time.time()
        a.record("10.0.0.1", "GET", "/inventory?cloud=aws", "inventory", 200, 12, at=now - 10)
        a.record("10.0.0.2", "POST", "/settings/notify/mute", "notify_settings_mute", 302, 5, form="route=dba", at=now - 5)
        a.record("10.0.0.2", "GET", "/", None, 401, 1, at=now - 1)
        rows = a.query()
        self.assertEqual([r["path"] for r in rows], ["/", "/settings/notify/mute", "/inventory?cloud=aws"])  # 최신 먼저
        self.assertEqual(rows[1]["form"], "route=dba")
        self.assertEqual(len(a.query(ip="10.0.0.2")), 2)
        self.assertEqual(len(a.query(method="POST")), 1)
        self.assertEqual(len(a.query(q="dba")), 1)
        self.assertEqual(len(a.query(q="inventory")), 1)
        self.assertEqual([r["status"] for r in a.query(status="denied")], [401])
        self.assertEqual(len(a.query(status="error")), 1)
        self.assertEqual(len(a.query(limit=1)), 1)
        sm = a.summary()
        self.assertEqual((sm["total"], sm["get"], sm["post"], sm["error"], sm["denied"]), (3, 2, 1, 1, 1))
        self.assertEqual(sm["ips"][0]["ip"], "10.0.0.2")
        self.assertEqual(sm["ips"][0]["n"], 2)

    def test_days_filter(self):
        a = AuditLog(self.path)
        a.record("1.1.1.1", "GET", "/old", "x", 200, at=time.time() - 3 * 86400)
        a.record("1.1.1.1", "GET", "/new", "x", 200)
        self.assertEqual([r["path"] for r in a.query(days=1)], ["/new"])
        self.assertEqual(len(a.query(days=7)), 2)

    def test_retention_purges_old_records(self):
        a = AuditLog(self.path, retention_days=180)
        now = time.time()
        a.record("1.1.1.1", "GET", "/old", "x", 200, at=now - 181 * 86400)
        a.record("1.1.1.1", "GET", "/keep", "x", 200, at=now - 179 * 86400)
        self.assertEqual(a.purge(now), 1)
        self.assertEqual([r["path"] for r in a.query()], ["/keep"])

    def test_purge_runs_automatically_on_record(self):
        a = AuditLog(self.path, retention_days=1)
        a._last_purge = time.time()  # 방금 정리함 → 다음 기록에서는 정리 안 함
        a.record("1.1.1.1", "GET", "/old", "x", 200, at=time.time() - 2 * 86400 - 10)
        self.assertEqual(len(a.query()), 1)
        a._last_purge = 0  # 정리 주기가 지남
        a.record("1.1.1.1", "GET", "/new", "x", 200)
        self.assertEqual([r["path"] for r in a.query()], ["/new"])

    def test_client_ip_ignores_forwarded_for_unless_trusted(self):
        self.assertEqual(AuditLog(self.path).client_ip("10.0.0.9", "1.2.3.4"), "10.0.0.9")
        t = AuditLog(self.path, trust_proxy=True)
        self.assertEqual(t.client_ip("10.0.0.9", "1.2.3.4, 10.0.0.9"), "1.2.3.4")
        self.assertEqual(t.client_ip("10.0.0.9", ""), "10.0.0.9")
        self.assertEqual(t.client_ip(None, None), "-")

    def test_disabled_writes_nothing(self):
        a = AuditLog(self.path, enabled=False)
        a.record("1.1.1.1", "GET", "/", "x", 200)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(a.query(), [])
        self.assertEqual(a.summary()["total"], 0)
        self.assertTrue(a.skip("/"))

    def test_skip_excluded_prefixes(self):
        a = AuditLog(self.path)
        self.assertTrue(a.skip("/static/style.css"))
        self.assertTrue(a.skip("/api/metrics"))
        self.assertTrue(a.skip("/api/netcheck/results"))
        self.assertFalse(a.skip("/inventory"))
        self.assertFalse(a.skip("/apis"))  # 앞부분이 '/api/' 인 주소만

    def test_from_config(self):
        a = AuditLog.from_config({"audit": {"retention_days": 30, "trust_proxy": True, "exclude": ["/api/"]}}, self.path)
        self.assertEqual((a.retention_days, a.trust_proxy, a.exclude), (30, True, ("/api/",)))
        d = AuditLog.from_config({}, self.path)
        self.assertEqual((d.retention_days, d.trust_proxy, d.enabled, d.path), (180, False, True, self.path))
        self.assertEqual(d.exclude, ("/static/", "/api/"))

    def test_db_error_does_not_raise(self):
        a = AuditLog(self.path)
        with mock.patch.object(a, "_conn", side_effect=__import__("sqlite3").OperationalError("locked")):
            a.record("1.1.1.1", "GET", "/", "x", 200)
        self.assertEqual(a.error, "locked")


class AuditPageTest(unittest.TestCase):
    """데모 앱에서 요청을 보내 기록 · 화면 · CSV 를 확인 (임시 폴더)."""

    @classmethod
    def setUpClass(cls):
        cls.cwd = os.getcwd()
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        os.chdir(cls.tmp.name)
        import app as A
        from dbaradar.web import core
        cls.core = core
        cls.client = A.create_app(demo=True).test_client()
        for _ in range(120):
            if A.svc().ready:
                break
            time.sleep(0.5)

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def setUp(self):
        a = self.core.AUDIT
        with a._db() as c:
            c.execute("DELETE FROM audit")

    def test_db_in_temp_folder(self):
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "data", "audit-demo.db")))

    def test_get_recorded_with_ip_and_query(self):
        self.client.get("/inventory?cloud=aws", environ_base={"REMOTE_ADDR": "10.1.2.3"},
                        headers={"User-Agent": "TestBrowser/1.0"})
        rows = self.core.AUDIT.query()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["ip"], r["method"], r["path"], r["endpoint"], r["status"]),
                         ("10.1.2.3", "GET", "/inventory?cloud=aws", "inventory", 200))
        self.assertEqual(r["agent"], "TestBrowser/1.0")
        self.assertIsNotNone(r["ms"])

    def test_static_not_recorded(self):
        self.client.get("/static/style.css").close()
        self.assertEqual(self.core.AUDIT.query(), [])

    def test_api_not_recorded(self):
        self.client.get("/api/metrics?key=x")
        self.client.get("/api/db-log-errors")
        self.client.get("/api/netcheck/targets")
        self.assertEqual(self.core.AUDIT.query(), [])
        self.client.get("/inventory")
        self.assertEqual([r["path"] for r in self.core.AUDIT.query()], ["/inventory"])

    def test_post_form_recorded_with_csrf_hidden(self):
        self.client.post("/refresh", data={"next": "/inventory", "csrf": "SECRET-CSRF"})
        r = self.core.AUDIT.query(method="POST")[0]
        self.assertEqual((r["path"], r["status"]), ("/refresh", 302))
        self.assertIn("next=/inventory", r["form"])
        self.assertNotIn("SECRET-CSRF", r["form"])

    def test_rejected_post_still_recorded(self):
        self.client.post("/people/sync", data={"csrf": "bad"})
        r = self.core.AUDIT.query(method="POST")[0]
        self.assertEqual((r["path"], r["status"]), ("/people/sync", 400))

    def test_auth_failure_recorded(self):
        with mock.patch.dict(os.environ, {"DBARADAR_BASIC_AUTH": "u:p"}):
            self.assertEqual(self.client.get("/").status_code, 401)
            ok = self.client.get("/", headers={"Authorization": "Basic dTpw"})  # u:p
            self.assertEqual(ok.status_code, 200)
        self.assertEqual([r["status"] for r in self.core.AUDIT.query()], [200, 401])
        self.assertEqual(self.core.AUDIT.query(status="denied")[0]["path"], "/")

    def test_forwarded_for_ignored_by_default(self):
        self.client.get("/", environ_base={"REMOTE_ADDR": "10.0.0.5"}, headers={"X-Forwarded-For": "6.6.6.6"})
        self.assertEqual(self.core.AUDIT.query()[0]["ip"], "10.0.0.5")

    def test_page_lists_records_and_filters(self):
        self.client.get("/versions", environ_base={"REMOTE_ADDR": "10.9.9.9"})
        self.client.post("/refresh", data={"next": "/"}, environ_base={"REMOTE_ADDR": "10.8.8.8"})
        r = self.client.get("/audit")
        body = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("감사 로그", body)
        self.assertIn("10.9.9.9", body)
        self.assertIn("/versions", body)
        self.assertIn("10.8.8.8", body)
        body = self.client.get("/audit?ip=10.9.9.9").get_data(as_text=True)
        self.assertIn("/versions", body)
        self.assertNotIn("10.8.8.8", body.split("<h2>기록")[1])
        body = self.client.get("/audit?method=POST").get_data(as_text=True)
        self.assertNotIn("/versions</td>", body)
        for u in ("/audit?days=bogus&method=DELETE&status=x", "/audit?days=180&status=denied", "/audit?q=%25"):
            self.assertEqual(self.client.get(u).status_code, 200, u)

    def test_menu_link(self):
        body = self.client.get("/").get_data(as_text=True)
        self.assertIn('href="/audit"', body)
        self.assertIn("감사 로그", body)

    def test_csv_download(self):
        self.client.post("/refresh", data={"next": "/", "csrf": "zzz"}, environ_base={"REMOTE_ADDR": "10.7.7.7"})
        r = self.client.get("/audit.csv?method=POST")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.headers["Content-Type"])
        self.assertIn("attachment", r.headers["Content-Disposition"])
        text = r.get_data(as_text=True)
        self.assertTrue(text.startswith("﻿시각,IP"))
        self.assertIn("10.7.7.7,POST,/refresh", text)
        self.assertNotIn("zzz", text)
        self.assertNotIn("/audit.csv", text.split("\n", 2)[1])  # POST 만 — 이 CSV 요청 자체(GET)는 없음


if __name__ == "__main__":
    unittest.main()
