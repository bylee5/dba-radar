"""알림별 정책(반복 주기 · 해소 · 조용한 시간) — 알림을 만들 때 알림마다 따로 정함."""
import os
import tempfile
import unittest
from datetime import datetime, timezone

from tests import ROOT  # noqa: F401
from tests.helpers import data_alert, db, metric_alert, notify_conf, snap
from dbaradar.history import History
from dbaradar.notify import Notifier, policy
from tests.test_notify_metrics import FakeAcct, FakeCW, rds

HOUR = 3600
DAY_KST = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)     # 12:00 KST
NIGHT_KST = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)  # 00:00 KST
CHECKS = {"sources": ["checks"]}


def dms_task(status="failed", ident="t1"):
    return {"kind": "task", "account": "prod", "region": "r", "id": ident, "status": status, "tables_errored": 0}


class PolicyResolveTest(unittest.TestCase):
    def test_overrides_and_effective(self):
        conf = {"alerts": [{"id": "repl", "repeat_hours": 1, "quiet_hours": ""}, {"id": "cpu80", "resolved": False, "repeat_hours": None}]}
        d = {"repeat_hours": 24, "resolved": True, "quiet_hours": "23:00-08:00"}
        self.assertEqual(policy.effective(conf, "alert:repl", d), {"repeat_hours": 1, "resolved": True, "quiet_hours": ""})
        self.assertEqual(policy.effective(conf, "alert:cpu80", d), {"repeat_hours": 24, "resolved": False, "quiet_hours": "23:00-08:00"})
        self.assertEqual(policy.effective(conf, "alert:nope", d), d)
        self.assertEqual(policy.pid_of({"event": "repl"}), "alert:repl")
        self.assertEqual(policy.form_id("alert:repl"), "alert-repl")


class NotifierPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.now = [1_000_000.0]
        self.hist = History(os.path.join(self.tmp.name, "h.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, repl=None, checks=None, changes=None, **common):
        conf = notify_conf(data_alert("replication", **(repl or {})),
                           data_alert("recommendations", options=CHECKS, **(checks or {})),
                           data_alert("inventory", **(changes or {})),
                           env="X", **{"repeat_hours": 24, "resolved": True, "quiet_hours": "", **common})
        return Notifier({"notify": conf}, self.tmp.name, sender=lambda u, p: self.sent.append(p), clock=lambda: self.now[0])

    def run_at(self, n, hours, s, when=DAY_KST):
        self.now[0] = 1_000_000.0 + hours * HOUR
        return n.run(s, self.hist, when)[0]

    def test_repeat_per_alert(self):
        n = self.make(repl={"repeat_hours": 1})
        self.run_at(n, 0, snap([]))
        broken = snap([db(public=True, log_exports=["e"])], dms=[dms_task()])
        self.assertEqual(self.run_at(n, 0.1, broken)["sent"], 2)                    # 복제 + 권장사항(퍼블릭)
        r = self.run_at(n, 1.2, broken)                                              # 복제만 1시간 반복
        self.assertEqual(r["sent"], 1)
        self.assertIn("[DMS]", self.sent[-1]["text"])
        self.assertNotIn("[점검]", self.sent[-1]["text"])

    def test_resolved_per_alert(self):
        n = self.make(checks={"resolved": False})
        self.run_at(n, 0, snap([]))
        self.run_at(n, 0.1, snap([db(public=True, log_exports=["e"])], dms=[dms_task()]))
        r = self.run_at(n, 0.2, snap([db(log_exports=["e"])]))                       # 둘 다 해소
        self.assertEqual(r["resolved"], 1)                                            # 복제만 '해소' 보냄
        self.assertIn("[DMS]", self.sent[-1]["text"])

    def test_quiet_per_alert_holds_and_keeps_record(self):
        n = self.make(checks={"quiet_hours": "23:00-08:00"})
        self.run_at(n, 0, snap([]))
        broken = snap([db(public=True, log_exports=["e"])], dms=[dms_task()])
        r = self.run_at(n, 0.1, broken, NIGHT_KST)
        self.assertEqual((r["sent"], r["held"]), (1, 1))                             # 복제는 보내고 권장사항은 보류
        self.assertNotIn("[점검]", self.sent[-1]["text"])
        r = self.run_at(n, 9, broken, DAY_KST)                                        # 조용한 시간 끝 → 보냄
        self.assertEqual(r["sent"], 1)
        self.assertIn("[점검]", self.sent[-1]["text"])
        # 밤에 해소되면 해소도 보류 · 기록 유지 → 낮에 '해소'
        self.run_at(n, 9.5, snap([db(log_exports=["e"])], dms=[dms_task()]), NIGHT_KST)
        self.assertTrue(any(k.startswith("recommendations|chk|") for k in n.route("dba").store.data["alerts"]))
        r = self.run_at(n, 10, snap([db(log_exports=["e"])], dms=[dms_task()]), DAY_KST)
        self.assertEqual(r["resolved"], 1)

    def test_quiet_changes_are_not_lost(self):
        n = self.make(changes={"quiet_hours": "23:00-08:00"})
        a, b = db(ident="a"), db(ident="b")
        scope = [["rds", "aws-main", "ap-northeast-2"]]
        self.hist.record(snap([a, b], scopes=scope))
        self.run_at(n, 0, snap([a, b]))
        self.hist.record(snap([a], scopes=scope))                                    # b 삭제 (밤)
        self.assertEqual(self.run_at(n, 1, snap([a]), NIGHT_KST)["sent"], 0)
        r = self.run_at(n, 9, snap([a]), DAY_KST)                                     # 낮에 그 변경을 보냄
        self.assertEqual(r["sent"], 1)
        self.assertIn("b 삭제", self.sent[-1]["text"])

    def test_common_quiet_still_default_but_override_always_sends(self):
        n = self.make(repl={"quiet_hours": ""}, quiet_hours="23:00-08:00")
        self.run_at(n, 0, snap([]))
        r = self.run_at(n, 0.1, snap([db(public=True, log_exports=["e"])], dms=[dms_task()]), NIGHT_KST)
        self.assertEqual((r["sent"], r["held"]), (1, 1))                             # 복제는 '항상 보냄'
        self.assertIn("[DMS]", self.sent[-1]["text"])

    def test_metric_alert_policy(self):
        conf = notify_conf(metric_alert("cpu", 80, aid="cpu80", repeat_hours=0.25), env="X", repeat_hours=24,
                           metric_logs={"enabled": False})
        n = Notifier({"notify": conf}, self.tmp.name, sender=lambda u, p: self.sent.append(p), clock=lambda: self.now[0])
        cw = FakeCW({("CPUUtilization", "a"): 10})

        def step(h):
            self.now[0] = 1_000_000.0 + h * HOUR
            return n.run_metrics(snap([rds("a")]), lambda x: FakeAcct(cw), DAY_KST)[0]
        step(0)
        cw.values[("CPUUtilization", "a")] = 95
        self.assertEqual(step(0.01)["sent"], 1)
        self.assertEqual(step(0.2)["sent"], 0)
        self.assertEqual(step(0.3)["sent"], 1)                                       # 알림별 15분 반복


if __name__ == "__main__":
    unittest.main()
