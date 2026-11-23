"""알림 × 서버 음소거: 한 알림을 특정 서버(DB · 복제 작업 · 계정)에 대해서만 음소거."""
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.notify import Notifier, alerts
from dbaradar.notify.dedup import FOREVER, DedupStore
from tests.test_notify_metrics import FakeAcct, FakeCW, rds

HOUR = 3600
DAY = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)


def A(key, pid, server, event="metrics"):
    return {"key": key, "state": "on", "severity": "warn", "event": event, "title": key, "text": "", "account": "a",
            "path": "/", "policy": pid, "server": server}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = DedupStore(os.path.join(self.tmp.name, "s.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_that_alert_on_that_server(self):
        self.s.mute(DedupStore.server_key("rule:cpu80", "db1"), 24, "db1", now=0)
        cpu1, cpu2 = A("met|cpu80|db1", "rule:cpu80", "db1"), A("met|cpu80|db2", "rule:cpu80", "db2")
        mem1 = A("met|mem90|db1", "rule:mem90", "db1")
        send, _ = self.s.plan([cpu1, cpu2, mem1], 24, True, HOUR)
        self.assertEqual(sorted(a["key"] for a in send), ["met|cpu80|db2", "met|mem90|db1"])   # db1 의 CPU 만 음소거
        send, _ = self.s.plan([cpu1], 24, True, 25 * HOUR)
        self.assertEqual([a["key"] for a in send], ["met|cpu80|db1"])                          # 기간 끝

    def test_resolved_also_muted_and_forever(self):
        a = A("met|cpu80|db1", "rule:cpu80", "db1")
        send, gone = self.s.plan([a], 24, True, 0)
        self.s.commit([a], send, gone, 0)
        self.s.mute(DedupStore.server_key("rule:cpu80", "db1"), FOREVER, now=0)
        self.assertEqual(self.s.plan([], 24, True, 10 ** 6), ([], []))                          # 해소도 안 보냄

    def test_event_alerts_have_servers(self):
        s = snap([db(public=True, log_exports=["e"])],
                 dms=[{"kind": "task", "account": "p", "region": "r", "id": "t1", "status": "failed", "tables_errored": 0}],
                 errors=[{"account": "p", "region": "r", "dataset": "rds", "error": "AccessDenied"}])
        got = {a["event"]: a for a in alerts.build(s, {}, [], ("replication", "checks", "collect_errors"))}
        self.assertEqual(got["replication"]["server"], "dms:p:r:t1")
        self.assertEqual(got["checks"]["server"], db()["key"])
        self.assertEqual(got["collect_errors"]["server"], "acct:p")


class NotifierServerMuteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.now = [1_000_000.0]
        rule = {"id": "cpu80", "name": "CPU 80", "metric": "cpu", "op": ">=", "threshold": 80, "minutes": 10,
                "severity": "warn", "enabled": True}
        cfg = {"notify": {"repeat_hours": 24, "rules": [rule], "metric_logs": {"enabled": False},
                          "slack": [{"name": "a", "webhook_env": "X", "events": ["metrics", "checks"]},
                                    {"name": "b", "webhook_env": "Y", "events": ["metrics"]}]}}
        self.n = Notifier(cfg, self.tmp.name, sender=lambda u, p: self.sent.append(p), clock=lambda: self.now[0])
        self.cw = FakeCW({("CPUUtilization", "x"): 10, ("CPUUtilization", "y"): 10})
        self.dbs = [rds("x"), rds("y")]

    def tearDown(self):
        self.tmp.cleanup()

    def step(self, h, x, y):
        self.now[0] = 1_000_000.0 + h * HOUR
        self.cw.values[("CPUUtilization", "x")], self.cw.values[("CPUUtilization", "y")] = x, y
        return self.n.run_metrics(snap(self.dbs), lambda n: FakeAcct(self.cw), DAY)

    def test_mute_one_server_on_all_routes(self):
        self.step(0, 10, 10)                                                                    # 기준점
        self.assertEqual(self.n.mute_server("*", "rule:cpu80", rds("x")["key"], 168, "x (prod)"), 2)
        res = self.step(0.1, 95, 95)
        self.assertEqual([r["sent"] for r in res], [1, 1])                                      # 두 경로 모두 y 만
        self.assertIn("[지표] y", self.sent[-1]["text"])
        self.assertNotIn("[지표] x", self.sent[-1]["text"])
        mutes = self.n.server_mutes("rule:cpu80")
        self.assertEqual([(m["label"], sorted(m["routes"])) for m in mutes], [("x (prod)", ["a", "b"])])
        self.n.unmute_server("*", "rule:cpu80", rds("x")["key"])
        self.assertEqual(self.n.server_mutes("rule:cpu80"), [])
        self.assertEqual([r["sent"] for r in self.step(0.2, 95, 95)], [1, 1])                   # 해제 → x 알림

    def test_server_options(self):
        s = snap(self.dbs + [db(kind="AliRDS", ident="ali", cloud="ali")],
                 dms=[{"kind": "task", "account": "p", "region": "r", "id": "t1"}],
                 dts=[{"account": "c", "region": "cn", "id": "j1", "name": "sync"}])
        self.assertEqual([k for k, _ in self.n.server_options("rule:cpu80", s)], [rds("x")["key"], rds("y")["key"]])  # 지표 대상만
        self.assertEqual(len(self.n.server_options("event:checks", s)), 3)
        self.assertEqual([k for k, _ in self.n.server_options("event:replication", s)], ["dms:p:r:t1", "dts:c:cn:j1"])
        self.assertIn(("acct:prod", "계정 prod"), self.n.server_options("event:collect_errors", s))
        self.assertEqual(self.n.server_options("rule:nope", s), [])

    def test_status_marks_muted_items(self):
        self.n.metric_status = {"at": 1, "alerts": [A("met|cpu80|kx", "rule:cpu80", "kx"), A("met|cpu80|ky", "rule:cpu80", "ky")]}
        self.n.mute_server("*", "rule:cpu80", "kx", 1, "x")
        row = {r["pid"]: r for r in self.n.status(snap([]))}["rule:cpu80"]
        self.assertEqual((row["count"], row["muted"]), (2, 1))
        self.assertEqual([m["server"] for m in row["server_mutes"]], ["kx"])


class PageTest(unittest.TestCase):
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
        from dbaradar.web import core
        cls.core = core
        cls.snap = A.svc().snapshot()

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def csrf(self):
        return re.search(r'name="csrf" value="([0-9a-f]+)"', self.client.get("/settings/notify").get_data(as_text=True)).group(1)

    def test_mute_server_from_page(self):
        from tests.test_notify_policy import form
        self.client.post("/settings/notify", data=dict(form(**{"r0_ev_checks": "1"}), csrf=self.csrf()))
        body = self.client.get("/settings/notify").get_data(as_text=True)
        self.assertIn('name="ms_event-replication_server"', body)
        self.assertIn("이 서버 음소거", body)                                                  # 문제 목록의 버튼
        task = next(t for t in self.snap["dms"] if t["kind"] == "task")
        server = f'dms:{task["account"]}:{task["region"]}:{task["id"]}'
        r = self.client.post("/settings/notify/mute-server", data={"csrf": self.csrf(), "ms_pid": "event:replication",
                                                                   "ms_event-replication_server": server,
                                                                   "ms_event-replication_hours": "168"}, follow_redirects=True)
        text = r.get_data(as_text=True)
        self.assertIn(f"DMS {task['id']}", text)
        self.assertIn("1주일 동안 음소거", text)
        self.assertEqual([m["server"] for m in self.core.NOTIFIER.server_mutes("event:replication")], [server])
        r = self.client.post("/settings/notify/mute-server", data={"csrf": self.csrf(), "ms_item": f"event:checks@@{self.snap['dbs'][0]['key']}",
                                                                   "ms_event-checks_hours": "forever"}, follow_redirects=True)
        self.assertIn("무기한", r.get_data(as_text=True))
        self.client.post("/settings/notify/unmute-server", data={"csrf": self.csrf(), "ums": f"event:replication@@{server}"})
        self.assertEqual(self.core.NOTIFIER.server_mutes("event:replication"), [])
        r = self.client.post("/settings/notify/mute-server", data={"csrf": self.csrf(), "ms_pid": "event:replication",
                                                                   "ms_event-replication_hours": "1"}, follow_redirects=True)
        self.assertIn("음소거할 서버를 고르세요", r.get_data(as_text=True))
        self.assertEqual(self.client.post("/settings/notify/mute-server", data={"ms_item": "x@@y", "hours": "1"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
