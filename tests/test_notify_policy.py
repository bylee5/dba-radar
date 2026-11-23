"""알림별 정책(반복 주기 · 해소 · 조용한 시간) · 알림 상태 표시."""
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone

from werkzeug.datastructures import MultiDict

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.history import History
from dbaradar.notify import Notifier, config, policy
from tests.test_notify_metrics import FakeAcct, FakeCW, rds

HOUR = 3600
DAY_KST = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)     # 12:00 KST
NIGHT_KST = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)  # 00:00 KST


def dms_task(status="failed", ident="t1"):
    return {"kind": "task", "account": "prod", "region": "r", "id": ident, "status": status, "tables_errored": 0}


class PolicyResolveTest(unittest.TestCase):
    def test_overrides_and_effective(self):
        conf = {"event_policies": {"replication": {"repeat_hours": 1, "quiet_hours": ""}},
                "rules": [{"id": "cpu80", "resolved": False, "repeat_hours": None}]}
        d = {"repeat_hours": 24, "resolved": True, "quiet_hours": "23:00-08:00"}
        self.assertEqual(policy.effective(conf, "event:replication", d), {"repeat_hours": 1, "resolved": True, "quiet_hours": ""})
        self.assertEqual(policy.effective(conf, "rule:cpu80", d), {"repeat_hours": 24, "resolved": False, "quiet_hours": "23:00-08:00"})
        self.assertEqual(policy.effective(conf, "event:checks", d), d)
        self.assertEqual(policy.pid_of({"event": "checks"}), "event:checks")


class NotifierPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.now = [1_000_000.0]
        self.hist = History(os.path.join(self.tmp.name, "h.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, **notify):
        cfg = {"notify": {"repeat_hours": 24, "resolved": True, "quiet_hours": "",
                          "slack": [{"name": "dba", "webhook_env": "X", "events": ["replication", "checks", "changes"]}],
                          **notify}}
        return Notifier(cfg, self.tmp.name, sender=lambda u, p: self.sent.append(p), clock=lambda: self.now[0])

    def run_at(self, n, hours, s, when=DAY_KST):
        self.now[0] = 1_000_000.0 + hours * HOUR
        return n.run(s, self.hist, when)[0]

    def test_repeat_per_alert(self):
        n = self.make(event_policies={"replication": {"repeat_hours": 1}})
        self.run_at(n, 0, snap([]))
        broken = snap([db(public=True, log_exports=["e"])], dms=[dms_task()])
        self.assertEqual(self.run_at(n, 0.1, broken)["sent"], 2)                    # 복제 + 점검(퍼블릭)
        r = self.run_at(n, 1.2, broken)                                              # 복제만 1시간 반복
        self.assertEqual(r["sent"], 1)
        self.assertIn("[DMS]", self.sent[-1]["text"])
        self.assertNotIn("[점검]", self.sent[-1]["text"])

    def test_resolved_per_alert(self):
        n = self.make(event_policies={"checks": {"resolved": False}})
        self.run_at(n, 0, snap([]))
        self.run_at(n, 0.1, snap([db(public=True, log_exports=["e"])], dms=[dms_task()]))
        r = self.run_at(n, 0.2, snap([db(log_exports=["e"])]))                       # 둘 다 해소
        self.assertEqual(r["resolved"], 1)                                            # 복제만 '해소' 보냄
        self.assertIn("[DMS]", self.sent[-1]["text"])

    def test_quiet_per_alert_holds_and_keeps_record(self):
        n = self.make(event_policies={"checks": {"quiet_hours": "23:00-08:00"}})
        self.run_at(n, 0, snap([]))
        broken = snap([db(public=True, log_exports=["e"])], dms=[dms_task()])
        r = self.run_at(n, 0.1, broken, NIGHT_KST)
        self.assertEqual((r["sent"], r["held"]), (1, 1))                             # 복제는 보내고 점검은 보류
        self.assertNotIn("[점검]", self.sent[-1]["text"])
        r = self.run_at(n, 9, broken, DAY_KST)                                        # 조용한 시간 끝 → 보냄
        self.assertEqual(r["sent"], 1)
        self.assertIn("[점검]", self.sent[-1]["text"])
        # 밤에 해소되면 해소도 보류 · 기록 유지 → 낮에 '해소'
        self.run_at(n, 9.5, snap([db(log_exports=["e"])], dms=[dms_task()]), NIGHT_KST)
        self.assertTrue(any(k.startswith("chk|") for k in n.route("dba").store.data["alerts"]))
        r = self.run_at(n, 10, snap([db(log_exports=["e"])], dms=[dms_task()]), DAY_KST)
        self.assertEqual(r["resolved"], 1)

    def test_quiet_changes_are_not_lost(self):
        n = self.make(event_policies={"changes": {"quiet_hours": "23:00-08:00"}})
        a, b = db(ident="a"), db(ident="b")
        scope = [["rds", "aws-main", "ap-northeast-2"]]
        self.hist.record(snap([a, b], scopes=scope))
        self.run_at(n, 0, snap([a, b]))
        self.hist.record(snap([a], scopes=scope))                                    # b 삭제 (밤)
        self.assertEqual(self.run_at(n, 1, snap([a]), NIGHT_KST)["sent"], 0)
        r = self.run_at(n, 9, snap([a]), DAY_KST)                                     # 낮에 그 변경을 보냄
        self.assertEqual(r["sent"], 1)
        self.assertIn("b 삭제", self.sent[-1]["text"])

    def test_route_quiet_still_default_but_override_always_sends(self):
        n = self.make(quiet_hours="23:00-08:00", event_policies={"replication": {"quiet_hours": ""}})
        self.run_at(n, 0, snap([]))
        r = self.run_at(n, 0.1, snap([db(public=True, log_exports=["e"])], dms=[dms_task()]), NIGHT_KST)
        self.assertEqual((r["sent"], r["held"]), (1, 1))                             # 복제는 '항상 보냄'
        self.assertIn("[DMS]", self.sent[-1]["text"])

    def test_metric_rule_policy(self):
        rule = {"id": "cpu80", "name": "CPU 80", "metric": "cpu", "op": ">=", "threshold": 80, "minutes": 10,
                "severity": "warn", "enabled": True, "repeat_hours": 0.25}
        cfg = {"notify": {"repeat_hours": 24, "rules": [rule], "metric_logs": {"enabled": False},
                          "slack": [{"name": "m", "webhook_env": "X", "events": ["metrics"]}]}}
        n = Notifier(cfg, self.tmp.name, sender=lambda u, p: self.sent.append(p), clock=lambda: self.now[0])
        cw = FakeCW({("CPUUtilization", "a"): 95})
        step = lambda h: (self.now.__setitem__(0, 1_000_000.0 + h * HOUR),  # noqa: E731
                          n.run_metrics(snap([rds("a")]), lambda x: FakeAcct(cw), DAY_KST))[1][0]
        cw.values[("CPUUtilization", "a")] = 10
        step(0)
        cw.values[("CPUUtilization", "a")] = 95
        self.assertEqual(step(0.01)["sent"], 1)
        self.assertEqual(step(0.2)["sent"], 0)
        self.assertEqual(step(0.3)["sent"], 1)                                       # 규칙별 15분 반복


class StatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_rows(self):
        cfg = {"notify": {"rules": [{"id": "cpu80", "name": "CPU 80", "metric": "cpu", "threshold": 80, "enabled": True},
                                    {"id": "off1", "name": "끈 규칙", "metric": "iops", "threshold": 1, "enabled": False}],
                          "slack": [{"name": "dba", "webhook_env": "X", "events": ["replication", "checks", "metrics"]}]}}
        n = Notifier(cfg, self.tmp.name)
        rows = {r["pid"]: r for r in n.status(snap([db(log_exports=["e"])], dms=[dms_task()]))}
        self.assertEqual(rows["event:replication"]["state"], "problem")
        self.assertEqual(rows["event:replication"]["count"], 1)
        self.assertEqual(rows["event:replication"]["by_sev"], {"bad": 1, "warn": 0, "info": 0})
        self.assertEqual(rows["event:checks"]["state"], "ok")
        self.assertEqual(rows["event:collect_errors"]["off_note"], "받는 경로 없음")
        self.assertEqual(rows["event:changes"]["state"], "info")
        self.assertEqual(rows["rule:cpu80"]["state"], "pending")                    # 아직 점검 전
        self.assertEqual(rows["rule:off1"]["state"], "off")
        n.metric_status = {"at": 1, "alerts": [{"key": "met|cpu80|k", "policy": "rule:cpu80", "title": "x"}]}
        rows = {r["pid"]: r for r in n.status(snap([]))}
        self.assertEqual((rows["rule:cpu80"]["state"], rows["rule:cpu80"]["count"]), ("problem", 1))
        n.metric_status = {"at": 2, "alerts": []}
        self.assertEqual({r["pid"]: r for r in n.status(snap([]))}["rule:cpu80"]["state"], "ok")


def form(**kw):
    base = {"repeat_hours": "24", "max_items": "20", "metric_interval_minutes": "10", "metric_logs_lines": "5",
            "r0_name": "dba", "r0_webhook_env": "X", "r0_ev_replication": "1", "r0_min_severity": "warn", "r0_enabled": "1",
            "m0_id": "cpu80", "m0_name": "CPU 80", "m0_metric": "cpu", "m0_op": ">=", "m0_threshold": "80", "m0_minutes": "10",
            "m0_enabled": "1", "m0_severity": "warn",
            "p_event-replication_repeat": "1", "p_event-replication_resolved": "", "p_event-replication_quiet": "none",
            "p_event-checks_repeat": "", "p_event-checks_resolved": "0", "p_event-checks_quiet": "custom",
            "p_event-checks_qs": "22:00", "p_event-checks_qe": "09:00",
            "p_rule-cpu80_repeat": "0.25", "p_rule-cpu80_quiet": "inherit"}
    base.update(kw)
    return MultiDict({k: v for k, v in base.items() if v is not None})


class PolicyFormTest(unittest.TestCase):
    def test_parse(self):
        conf, errors = config.from_form(form())
        self.assertEqual(errors, [])
        self.assertEqual(conf["event_policies"], {"replication": {"repeat_hours": 1.0, "quiet_hours": ""},
                                                  "checks": {"resolved": False, "quiet_hours": "22:00-09:00"}})
        self.assertEqual(conf["rules"][0]["repeat_hours"], 0.25)
        self.assertNotIn("quiet_hours", conf["rules"][0])                           # 공통 따름

    def test_errors(self):
        _, errors = config.from_form(form(**{"p_event-checks_qe": ""}))
        self.assertTrue(any("조용한 시간" in e for e in errors))
        _, errors = config.from_form(form(**{"p_rule-cpu80_repeat": "7"}))
        self.assertTrue(any("반복 주기" in e for e in errors))


class StatusPageTest(unittest.TestCase):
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

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def csrf(self):
        return re.search(r'name="csrf" value="([0-9a-f]+)"', self.client.get("/settings/notify").get_data(as_text=True)).group(1)

    def test_status_table_and_dashboard_card(self):
        self.assertNotIn("알림 상태", self.client.get("/").get_data(as_text=True))  # 경로가 없으면 카드 없음
        self.client.post("/settings/notify", data=dict(form(), csrf=self.csrf()))
        body = self.client.get("/settings/notify").get_data(as_text=True)
        self.assertIn("알림별 상태 · 정책", body)
        self.assertIn("● 문제", body)                                                # 데모의 DMS 오류 작업
        self.assertIn('name="p_event-replication_repeat"', body)
        self.assertRegex(body, r'name="p_event-replication_repeat">.*?<option value="1" selected>', )
        dash = self.client.get("/").get_data(as_text=True)
        self.assertIn("알림 상태", dash)
        self.assertIn("/settings/notify#status", dash)


if __name__ == "__main__":
    unittest.main()
