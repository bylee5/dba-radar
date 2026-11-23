"""Slack 알림: 알림 만들기 · 반복 방지 · 메시지 · 전송 (실제 Slack 에는 보내지 않음)."""
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from io import BytesIO
from unittest import mock

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.history import History
from dbaradar.notify import Notifier, alerts, slack
from dbaradar.notify.dedup import DedupStore, in_quiet

HOUR = 3600


def dms_task(status="running", errored=0, ident="t1"):
    return {"kind": "task", "account": "prod", "region": "ap-northeast-2", "id": ident, "status": status,
            "tables_errored": errored, "last_failure": "Last Error ODBC" if status == "failed" else "", "stop_reason": ""}


def dts_job(status_norm="running", delay=0, ident="dts1"):
    return {"account": "ali", "region": "cn-shanghai", "id": ident, "name": "sync-a", "status": status_norm.title(),
            "status_norm": status_norm, "delay_ms": delay, "error": ""}


# ---------------------------------------------------------------- 알림 만들기
class AlertsTest(unittest.TestCase):
    def test_replication(self):
        s = snap([], dms=[dms_task("running"), dms_task("failed", ident="t2"), dms_task("running", 3, "t3")],
                 dts=[dts_job("running", 5_000), dts_job("running", 120_000, "d2"), dts_job("failed", ident="d3")])
        got = {a["key"]: a for a in alerts.replication_alerts(s, 60_000)}
        self.assertEqual(set(got), {"dms|prod|ap-northeast-2|t2", "dms|prod|ap-northeast-2|t3", "dts|ali|cn-shanghai|d2",
                                    "dts|ali|cn-shanghai|d3"})
        self.assertEqual(got["dts|ali|cn-shanghai|d2"]["severity"], "warn")
        self.assertIn("마지막 오류: Last Error ODBC", got["dms|prod|ap-northeast-2|t2"]["detail"])   # 오류 내용 전체

    def test_change_alerts_severity_and_skip(self):
        rows = [
            {"id": 1, "change": "created", "key": "k1", "rtype": "RDS", "account": "a", "region": "r", "name": "db1"},
            {"id": 2, "change": "deleted", "key": "k2", "rtype": "RDS", "account": "a", "region": "r", "name": "db2"},
            {"id": 3, "change": "modified", "key": "k3", "rtype": "RDS", "account": "a", "region": "r", "name": "db3",
             "field": "public", "field_label": "퍼블릭 액세스", "old": "아니오", "new": "예"},
            {"id": 4, "change": "modified", "key": "k4", "rtype": "RDS", "account": "a", "region": "r", "name": "db4",
             "field": "tags", "old": "-", "new": "x"},
        ]
        got = {a["key"]: a for a in alerts.change_alerts(rows)}
        self.assertEqual(set(got), {"chg|1", "chg|2", "chg|3"})               # 태그 변경은 알리지 않음
        self.assertEqual((got["chg|1"]["severity"], got["chg|2"]["severity"], got["chg|3"]["severity"]), ("info", "bad", "bad"))
        self.assertIn("아니오 → 예", got["chg|3"]["text"])
        self.assertTrue(all(a["state"] == "once" for a in got.values()))
        self.assertEqual(got["chg|2"]["path"], "/changes")                     # 삭제된 DB 는 상세 화면이 없음

    def test_collect_errors_grouped_by_account_dataset(self):
        s = snap([], errors=[{"account": "a", "region": r, "dataset": "rds", "error": "AccessDenied x"} for r in ("r1", "r2")]
                 + [{"account": "a", "region": "r1", "dataset": "rds", "error": "CachedDenied: AccessDenied x"},
                    {"account": "b", "region": "-", "dataset": "regions", "error": "ExpiredToken"}])
        got = {a["key"]: a for a in alerts.collect_error_alerts(s)}
        self.assertEqual(set(got), {"err|a|rds", "err|b|regions"})
        self.assertEqual(got["err|a|rds"]["state"], "권한 없음")               # CachedDenied 도 같은 상태 → 반복 안 함
        self.assertEqual(got["err|b|regions"]["severity"], "bad")

    def test_checks_high_only_is_bad(self):
        s = snap([db(public=True, log_exports=["e"])])
        got = alerts.check_alerts(s, {})
        self.assertEqual([(a["severity"], a["title"].split("— ")[1]) for a in got], [("bad", "퍼블릭 액세스")])


# ---------------------------------------------------------------- 반복 방지
def A(key, state="on", sev="bad", event="replication"):
    return {"key": key, "state": state, "severity": sev, "event": event, "title": key, "text": "", "account": "a", "path": "/"}


class DedupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DedupStore(os.path.join(self.tmp.name, "s.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def cycle(self, alerts_, now, repeat=24, resolved=True):
        send, gone = self.store.plan(alerts_, repeat, resolved, now)
        self.store.commit(alerts_, send, gone, now)
        return sorted(a["key"] for a in send), sorted(g["key"] for g in gone)

    def test_new_then_quiet_then_repeat(self):
        self.assertEqual(self.cycle([A("x")], 0), (["x"], []))
        self.assertEqual(self.cycle([A("x")], 1 * HOUR), ([], []))             # 같은 상태 계속 → 보내지 않음
        self.assertEqual(self.cycle([A("x")], 23 * HOUR), ([], []))
        self.assertEqual(self.cycle([A("x")], 24 * HOUR), (["x"], []))         # repeat_hours 지나면 다시
        self.assertEqual(self.cycle([A("x")], 25 * HOUR), ([], []))

    def test_state_change_resends(self):
        self.cycle([A("x", "stopped")], 0)
        send, _ = self.store.plan([A("x", "failed")], 24, True, HOUR)
        self.assertEqual([(a["key"], a["why"], a["prev_state"]) for a in send], [("x", "changed", "stopped")])

    def test_resolved_once(self):
        self.cycle([A("x")], 0)
        self.assertEqual(self.cycle([], HOUR), ([], ["x"]))
        self.assertEqual(self.cycle([], 2 * HOUR), ([], []))                   # 해소는 한 번만
        self.assertEqual(self.cycle([A("x")], 3 * HOUR), (["x"], []))          # 다시 생기면 새 알림

    def test_no_repeat_when_zero(self):
        self.cycle([A("x")], 0)
        self.assertEqual(self.cycle([A("x")], 1000 * HOUR, repeat=0), ([], []))

    def test_once_alerts_sent_once(self):
        self.assertEqual(self.cycle([A("chg|1", "once")], 0), (["chg|1"], []))
        self.assertEqual(self.cycle([A("chg|1", "once")], HOUR), ([], []))
        self.assertEqual(self.cycle([], 2 * HOUR), ([], []))                   # 변경 이력은 '해소' 없음

    def test_survives_restart(self):
        self.cycle([A("x")], 0)
        again = DedupStore(self.store.path)
        self.assertEqual(again.plan([A("x")], 24, True, HOUR), ([], []))

    def test_quiet_hours(self):
        kst_2330 = datetime(2026, 11, 23, 14, 30, tzinfo=timezone.utc)      # 23:30 KST
        kst_1200 = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)        # 12:00 KST
        self.assertTrue(in_quiet("23:00-08:00", 9, kst_2330))
        self.assertFalse(in_quiet("23:00-08:00", 9, kst_1200))
        self.assertTrue(in_quiet("12:00-13:00", 9, kst_1200))
        self.assertFalse(in_quiet(None, 9, kst_2330))
        self.assertFalse(in_quiet("bad", 9, kst_2330))


# ---------------------------------------------------------------- Slack 메시지 · 전송
class SlackTest(unittest.TestCase):
    def test_message_orders_by_severity_and_truncates(self):
        items = [dict(A(f"w{i}", sev="warn"), why="new") for i in range(5)] + [dict(A("b1"), why="changed")]
        msg = slack.build_message("Radar", items, [{"title": "old <x>", "key": "o"}], "https://r.example/", max_items=3)
        self.assertTrue(msg["text"].startswith("Radar 알림 6건 (심각 1) · 해소 1건"))
        body = msg["blocks"][1]["text"]["text"]
        self.assertTrue(body.index("b1") < body.index("w0"))                   # 심각한 것 먼저
        self.assertIn("외 4건", body)
        self.assertIn("<https://r.example/|", body)

    def test_escapes_and_no_link_without_base_url(self):
        msg = slack.build_message("R", [dict(A("<b>&"), why="new")], [], "")
        self.assertIn("&lt;b&gt;&amp;", msg["text"])
        self.assertNotIn("<http", msg["text"])

    def _resp(self, body=b"ok"):
        r = mock.MagicMock()
        r.__enter__.return_value.read.return_value = body
        return r

    def test_send_ok_and_payload(self):
        with mock.patch("urllib.request.urlopen", return_value=self._resp()) as u:
            slack.send("https://hooks.slack.com/services/X", {"text": "hi"})
        req = u.call_args[0][0]
        self.assertEqual(json.loads(req.data), {"text": "hi"})

    def test_send_errors_never_reveal_url(self):
        url = "https://hooks.slack.com/services/SECRET123"
        err = urllib.error.HTTPError(url, 404, "nf", {}, BytesIO(b"no_service"))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(slack.SlackError) as cm:
                slack.send(url, {"text": "x"})
        self.assertNotIn("SECRET123", str(cm.exception))
        self.assertIn("404", str(cm.exception))
        with self.assertRaises(slack.SlackError):
            slack.send("", {"text": "x"})
        with self.assertRaises(slack.SlackError):
            slack.send("http://insecure", {"text": "x"})

    def test_retry_after_429(self):
        e429 = urllib.error.HTTPError("u", 429, "slow", {"Retry-After": "2"}, BytesIO(b""))
        waits = []
        with mock.patch("urllib.request.urlopen", side_effect=[e429, self._resp()]):
            slack.send("https://hooks.slack.com/x", {"text": "x"}, sleep=waits.append)
        self.assertEqual(waits, [2])


# ---------------------------------------------------------------- 전체 흐름
class NotifierTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.fail = False
        self.now = [1_000_000.0]
        self.hist = History(os.path.join(self.tmp.name, "h.db"))
        cfg = {"site_name": "Radar", "notify": {"base_url": "https://r", "repeat_hours": 24,
                                                 "slack": [{"name": "dba", "webhook_env": "TEST_HOOK", "min_severity": "warn"}]}}
        self.n = Notifier(cfg, self.tmp.name, sender=self._send, clock=lambda: self.now[0])
        os.environ["TEST_HOOK"] = "https://hooks.slack.com/services/T"

    def tearDown(self):
        os.environ.pop("TEST_HOOK", None)
        self.tmp.cleanup()

    def _send(self, url, payload):
        if self.fail:
            raise slack.SlackError("HTTP 500")
        self.sent.append(payload)

    def run_at(self, hours, s, now_dt=None):
        self.now[0] = 1_000_000.0 + hours * HOUR
        return self.n.run(s, self.hist, now_dt or datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc))[0]

    def test_first_run_is_baseline_then_only_new(self):
        broken = snap([], dms=[dms_task("failed")])
        r = self.run_at(0, broken)
        self.assertEqual(r["baseline"], 1)
        self.assertIn("알림을 시작합니다", self.sent[-1]["text"])               # 기존 문제는 쏟아내지 않음
        self.assertEqual(self.run_at(1, broken)["sent"], 0)
        r = self.run_at(2, snap([], dms=[dms_task("failed"), dms_task("failed", ident="t9")]))
        self.assertEqual(r["sent"], 1)
        self.assertIn("t9", self.sent[-1]["text"])

    def test_failed_send_is_retried_next_cycle(self):
        self.run_at(0, snap([]))
        self.fail = True
        r = self.run_at(1, snap([], dms=[dms_task("failed")]))
        self.assertIn("HTTP 500", r["error"])
        self.assertIn("TEST_HOOK", r["error"])                                 # 어떤 환경변수인지만 표시
        self.fail = False
        self.assertEqual(self.run_at(2, snap([], dms=[dms_task("failed")]))["sent"], 1)

    def test_resolved_message(self):
        self.run_at(0, snap([]))
        self.run_at(1, snap([], dms=[dms_task("failed")]))
        r = self.run_at(2, snap([]))
        self.assertEqual(r["resolved"], 1)
        self.assertIn("해소", self.sent[-1]["text"])

    def test_quiet_hours_hold_then_send(self):
        self.n.routes[0].quiet_hours = "23:00-08:00"
        self.run_at(0, snap([]))
        night = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)            # 00:00 KST
        self.assertEqual(self.run_at(1, snap([], dms=[dms_task("failed")]), night)["skipped"], "quiet_hours")
        self.assertEqual(self.run_at(9, snap([], dms=[dms_task("failed")]))["sent"], 1)

    def test_history_changes_sent_once(self):
        a, b = db(ident="a"), db(ident="b")
        scope = [["rds", "aws-main", "ap-northeast-2"]]
        self.hist.record(snap([a, b], scopes=scope))
        self.run_at(0, snap([a, b]))                                            # 기준점
        self.hist.record(snap([a], scopes=scope))                               # b 삭제 → 변경 이력
        r = self.run_at(1, snap([a]))
        self.assertEqual(r["sent"], 1)
        self.assertIn("b 삭제", self.sent[-1]["text"])
        self.assertEqual(self.run_at(2, snap([a]))["sent"], 0)

    def test_min_severity_and_accounts_filter(self):
        route = self.n.routes[0]
        self.assertFalse(route.wants(A("x", sev="info")))
        route.accounts = ["stg-*"]
        self.assertFalse(route.wants(A("x")))
        self.assertTrue(route.wants({**A("x"), "account": "stg-1"}))

    def test_disabled_without_config(self):
        self.assertFalse(Notifier({}, self.tmp.name).enabled)


if __name__ == "__main__":
    unittest.main()
