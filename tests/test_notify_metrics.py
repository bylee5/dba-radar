"""알림 보완: 지표 임계값 · 음소거 · 반복 주기/점검 주기 · 판정 범위 분리 · 오류 내용 · 여러 웹훅/채널."""
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone

from werkzeug.datastructures import MultiDict

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.notify import Notifier, config, metrics, slack
from dbaradar.notify.dedup import FOREVER, DedupStore

HOUR = 3600
GB = 1024 ** 3


class FakeCW:
    """get_metric_data 흉내: (지표 이름, DB/인스턴스 ID) → 값."""

    def __init__(self, values):
        self.values, self.calls = values, []

    def get_metric_data(self, MetricDataQueries, **kw):
        self.calls.append(len(MetricDataQueries))
        out = []
        for q in MetricDataQueries:
            ms = q["MetricStat"]
            v = self.values.get((ms["Metric"]["MetricName"], ms["Metric"]["Dimensions"][0]["Value"]))
            out.append({"Id": q["Id"], "Values": [] if v is None else [v * (ms["Period"] if ms["Stat"] == "Sum" else 1)],
                        "Timestamps": [kw["EndTime"]] if v is not None else []})
        return {"MetricDataResults": out}


class FakeAcct:
    def __init__(self, cw):
        self.cw = cw

    def client(self, service, region):
        assert service == "cloudwatch"
        return self.cw


def rds(ident, **kw):
    return db(kind="RDS", ident=ident, account="prod", spec="2 vCPU / 8 GiB", allocated_storage=100, **kw)


RULES = [
    {"id": "cpu80", "name": "CPU 80% 이상", "metric": "cpu", "op": ">=", "threshold": 80, "minutes": 10, "severity": "warn"},
    {"id": "mem90", "name": "메모리 90%", "metric": "mem_used", "op": ">=", "threshold": 90, "minutes": 10, "severity": "warn"},
    {"id": "disk80", "name": "디스크 80%", "metric": "disk_used", "op": ">=", "threshold": 80, "minutes": 10, "severity": "bad"},
    {"id": "net", "name": "네트워크 50MB/s", "metric": "net", "op": ">=", "threshold": 50, "minutes": 10, "severity": "warn"},
    {"id": "iops", "name": "IOPS 1000", "metric": "iops", "op": ">=", "threshold": 1000, "minutes": 5, "severity": "warn"},
]


# ---------------------------------------------------------------- 지표 규칙
class MetricsTest(unittest.TestCase):
    def test_normalize(self):
        d = rds("a")
        self.assertAlmostEqual(metrics.normalize("mem_used", 0.8 * GB, d), 90.0)          # 8GiB 중 0.8GiB 여유 → 90%
        self.assertAlmostEqual(metrics.normalize("disk_used", 15 * GB, d), 85.0)          # 100GiB 중 15GiB 여유 → 85%
        self.assertAlmostEqual(metrics.normalize("net", 60 * 1024 ** 2, d), 60.0)
        self.assertIsNone(metrics.normalize("mem_used", 1, db(kind="RDS", spec="")))       # 사양을 모르면 계산 안 함

    def test_targets_and_applies(self):
        aurora_cluster = db(kind="Aurora", ident="c", role="cluster")
        ali = db(kind="AliRDS", ident="x", cloud="ali")
        stopped = rds("s", status="stopped")
        self.assertEqual([d["id"] for d in metrics.targets([rds("a"), aurora_cluster, ali, stopped])], ["a"])
        disk = RULES[2]
        self.assertTrue(metrics.applies(disk, rds("a")))
        self.assertFalse(metrics.applies(disk, db(kind="Aurora", ident="m", allocated_storage=None)))   # 공유 스토리지
        self.assertFalse(metrics.applies({**RULES[0], "accounts": ["stg-*"]}, rds("a")))
        self.assertFalse(metrics.applies({**RULES[0], "kinds": ["EC2"]}, rds("a")))
        self.assertFalse(metrics.applies({**RULES[0], "enabled": False}, rds("a")))

    def test_evaluate(self):
        cw = FakeCW({("CPUUtilization", "a"): 95, ("CPUUtilization", "b"): 20,
                     ("FreeableMemory", "a"): 0.5 * GB, ("FreeStorageSpace", "a"): 10 * GB,
                     ("NetworkReceiveThroughput", "b"): 40 * 1024 ** 2, ("NetworkTransmitThroughput", "b"): 20 * 1024 ** 2,
                     ("ReadIOPS", "b"): 600, ("WriteIOPS", "b"): 300})
        alerts, errors = metrics.evaluate(RULES, [rds("a"), rds("b")], lambda name: FakeAcct(cw))
        self.assertEqual(errors, [])
        got = {a["key"]: a for a in alerts}
        self.assertEqual(set(got), {"met|cpu80|" + rds("a")["key"], "met|mem90|" + rds("a")["key"],
                                    "met|disk80|" + rds("a")["key"], "met|net|" + rds("b")["key"]})   # IOPS 900 < 1000
        a = got["met|disk80|" + rds("a")["key"]]
        self.assertEqual((a["severity"], a["event"], a["value"]), ("bad", "metrics", 90.0))
        self.assertIn("최근 10분 평균", a["text"])
        self.assertIn("기준 >= 80%", a["text"])

    def test_errors_are_reported_not_raised(self):
        class Boom:
            def client(self, *a):
                raise RuntimeError("AccessDenied cloudwatch")
        alerts, errors = metrics.evaluate(RULES[:1], [rds("a")], lambda n: Boom())
        self.assertEqual(alerts, [])
        self.assertIn("AccessDenied", errors[0])

    def test_cost_estimate(self):
        pairs = metrics.plan_queries(RULES, [rds("a"), rds("b")])
        n = metrics.query_count(pairs)       # cpu1 + mem1 + disk1 + net2 + iops2 = 7 / DB
        self.assertEqual(n, 14)
        self.assertEqual(metrics.monthly_cost(n, 10), round(14 * 4320 * 0.01 / 1000, 2))


# ---------------------------------------------------------------- 음소거 · 범위
def A(key, event="replication", state="on", sev="bad"):
    return {"key": key, "state": state, "severity": sev, "event": event, "title": key, "text": "", "account": "a", "path": "/"}


class MuteScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = DedupStore(os.path.join(self.tmp.name, "s.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def cycle(self, alerts, now, events=None):
        send, gone = self.s.plan(alerts, 24, True, now, events)
        self.s.commit(alerts, send, gone, now, events)
        return sorted(a["key"] for a in send), sorted(g["key"] for g in gone)

    def test_mute_for_a_while_then_alert_again(self):
        self.s.mute("x", 24, "x", now=0)
        self.assertEqual(self.cycle([A("x")], 1 * HOUR), ([], []))
        self.assertEqual(self.cycle([A("x")], 23 * HOUR), ([], []))
        self.assertEqual(self.cycle([A("x")], 25 * HOUR), (["x"], []))           # 음소거 끝 → 계속되면 알림

    def test_mute_forever_and_unmute(self):
        self.cycle([A("x")], 0)
        self.s.mute("x", FOREVER, now=0)
        self.assertEqual(self.cycle([], 1000 * HOUR), ([], []))                  # 해소 알림도 안 보냄
        self.assertEqual(self.cycle([A("x")], 1001 * HOUR), ([], []))
        self.assertEqual(len(self.s.mutes(1001 * HOUR)), 1)
        self.s.unmute("x")
        self.assertEqual(self.cycle([A("x")], 1002 * HOUR), (["x"], []))

    def test_route_mute(self):
        self.assertFalse(self.s.route_muted(0))
        self.s.mute_route(1, now=0)
        self.assertTrue(self.s.route_muted(HOUR / 2))
        self.assertFalse(self.s.route_muted(2 * HOUR))
        self.s.mute_route(FOREVER, now=0)
        self.assertTrue(self.s.route_muted(10 ** 9))
        self.s.unmute_route()
        self.assertFalse(self.s.route_muted(0))

    def test_metrics_and_main_do_not_resolve_each_other(self):
        self.cycle([A("dms|1"), A("met|cpu|1", "metrics")], 0)
        self.assertEqual(self.cycle([A("dms|1")], HOUR, {"replication"}), ([], []))           # 지표 기록은 그대로
        self.assertEqual(self.cycle([], 2 * HOUR, {"metrics"}), ([], ["met|cpu|1"]))         # 지표 판정에서만 해소
        self.assertIn("dms|1", self.s.data["alerts"])


# ---------------------------------------------------------------- 메시지 · 채널
class SlackDetailTest(unittest.TestCase):
    def test_detail_and_channel(self):
        a = {**A("dms|t"), "why": "new", "detail": "마지막 오류: ODBC <error>\n중지 사유: Stop Reason FATAL_ERROR"}
        msg = slack.build_message("R", [a], [], "", channel="#dba-alert")
        self.assertEqual(msg["channel"], "#dba-alert")
        self.assertIn("> 마지막 오류: ODBC &lt;error&gt;", msg["text"])
        self.assertIn("> 중지 사유: Stop Reason FATAL_ERROR", msg["text"])
        self.assertNotIn("channel", slack.build_message("R", [a], [], ""))


# ---------------------------------------------------------------- 입력 검증
def form(**kw):
    base = {"base_url": "", "repeat_hours": "0.25", "resolved": "1", "max_items": "20", "metric_interval_minutes": "5",
            "r0_name": "dba", "r0_webhook_env": "SLACK_DBA", "r0_channel": "#dba-alert", "r0_ev_metrics": "1",
            "r0_min_severity": "warn", "r0_accounts": "*", "r0_enabled": "1",
            "r1_name": "oncall", "r1_webhook_env": "SLACK_ONCALL", "r1_ev_replication": "1", "r1_min_severity": "bad",
            "r1_accounts": "prod*", "r1_enabled": "1",
            "m0_id": "cpu80", "m0_name": "CPU 80", "m0_metric": "cpu", "m0_op": ">=", "m0_threshold": "80", "m0_minutes": "10",
            "m0_kind_RDS": "1", "m0_severity": "warn", "m0_accounts": "*", "m0_enabled": "1",
            "m1_id": "", "m1_name": "", "m1_metric": "cpu", "m1_threshold": ""}                    # 빈 새 규칙 줄은 무시
    base.update(kw)
    return MultiDict({k: v for k, v in base.items() if v is not None})


class FormTest(unittest.TestCase):
    def test_valid(self):
        conf, errors = config.from_form(form())
        self.assertEqual(errors, [])
        self.assertEqual((conf["repeat_hours"], conf["metric_interval_minutes"]), (0.25, 5))
        self.assertEqual([r["name"] for r in conf["slack"]], ["dba", "oncall"])               # 웹훅 · 채널 여러 개
        self.assertEqual(conf["slack"][0]["channel"], "#dba-alert")
        self.assertEqual(conf["rules"], [{"id": "cpu80", "name": "CPU 80", "metric": "cpu", "op": ">=", "threshold": 80.0,
                                          "minutes": 10, "kinds": ["RDS"], "accounts": ["*"], "severity": "warn",
                                          "enabled": True}])

    def test_errors(self):
        for kw in ({"repeat_hours": "5"}, {"metric_interval_minutes": "7"}, {"m0_threshold": "120"},
                   {"m0_threshold": "x"}, {"m0_metric": "nope"}, {"m0_minutes": "3"}, {"r0_channel": "#한글"}):
            with self.subTest(kw=kw):
                _, errors = config.from_form(form(**kw))
                self.assertTrue(errors, kw)

    def test_new_rule_and_delete(self):
        conf, _ = config.from_form(form(m1_name="디스크 85", m1_metric="disk_used", m1_threshold="85", m1_enabled="1",
                                        m1_kind_RDS="1", m0_delete="1"))
        self.assertEqual([(r["metric"], r["threshold"]) for r in conf["rules"]], [("disk_used", 85.0)])
        self.assertTrue(conf["rules"][0]["id"])


# ---------------------------------------------------------------- 지표 판정 전체 흐름
class RunMetricsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.now = [1_000_000.0]
        cfg = {"notify": {"repeat_hours": 1, "metric_interval_minutes": 5, "rules": RULES[:1],
                          "slack": [{"name": "dba", "webhook_env": "X", "channel": "#dba", "events": ["metrics"]}]}}
        self.n = Notifier(cfg, self.tmp.name, sender=lambda u, p: self.sent.append(p), clock=lambda: self.now[0])
        self.cw = FakeCW({("CPUUtilization", "a"): 50})

    def tearDown(self):
        self.tmp.cleanup()

    def run_at(self, hours, cpu):
        self.now[0] = 1_000_000.0 + hours * HOUR
        self.cw.values[("CPUUtilization", "a")] = cpu
        return self.n.run_metrics(snap([rds("a")]), lambda name: FakeAcct(self.cw),
                                  datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc))[0]

    def test_baseline_breach_repeat_resolve(self):
        self.assertTrue(self.n.metrics_enabled)
        self.assertEqual(self.run_at(0, 50)["baseline"], 0)
        self.assertIn("지표 임계값 알림을 시작합니다", self.sent[-1]["text"])
        self.assertEqual(self.sent[-1]["channel"], "#dba")
        self.assertEqual(self.run_at(0.1, 95)["sent"], 1)                                 # 새로 넘음
        self.assertIn("CPU 80% 이상", self.sent[-1]["text"])
        self.assertEqual(self.run_at(0.5, 96)["sent"], 0)                                 # 계속 · 반복 주기 전
        self.assertEqual(self.run_at(1.2, 97)["sent"], 1)                                 # 반복 주기(1시간) 지남
        self.assertEqual(self.run_at(1.3, 30)["resolved"], 1)                             # 내려감 → 해소

    def test_route_mute_skips(self):
        self.run_at(0, 50)
        self.n.mute_route("dba", 1)
        self.assertEqual(self.run_at(0.1, 95)["skipped"], "muted")
        self.assertEqual(self.run_at(2, 95)["sent"], 1)                                   # 음소거 끝 → 알림

    def test_disabled_without_metric_route(self):
        self.n.reconfigure({**self.n.conf, "slack": [{"name": "dba", "webhook_env": "X", "events": ["replication"]}]})
        self.assertFalse(self.n.metrics_enabled)
        self.assertEqual(self.n.run_metrics(snap([rds("a")]), lambda n: FakeAcct(self.cw)), [])
        self.assertIn("없음", self.n.metric_status["skipped"])


# ---------------------------------------------------------------- 화면 (음소거 · 지금 점검)
class PageMuteTest(unittest.TestCase):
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

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def csrf(self):
        body = self.client.get("/settings/notify").get_data(as_text=True)
        return re.search(r'name="csrf" value="([0-9a-f]+)"', body).group(1)

    def test_page_sections(self):
        body = self.client.get("/settings/notify").get_data(as_text=True)
        for t in ("지표 임계값 규칙", "점검 주기", "예상 비용", "경로별 상태 · 음소거", "1주일", "무기한"):
            self.assertIn(t, body)

    def test_mute_unmute_and_route_mute(self):
        self.client.post("/settings/notify", data=dict(form(), csrf=self.csrf()))
        r = self.client.post("/settings/notify/mute", data={"csrf": self.csrf(), "route": "dba", "key": "dms|x",
                                                            "title": "DMS x", "hours": "168"}, follow_redirects=True)
        self.assertIn("1주일 동안 음소거", r.get_data(as_text=True))
        self.assertTrue(self.core.NOTIFIER.route("dba").store.muted("dms|x"))
        self.assertIn("DMS x", self.client.get("/settings/notify").get_data(as_text=True))
        self.client.post("/settings/notify/unmute", data={"csrf": self.csrf(), "route": "dba", "key": "dms|x"})
        self.assertFalse(self.core.NOTIFIER.route("dba").store.muted("dms|x"))
        r = self.client.post("/settings/notify/mute-route", data={"csrf": self.csrf(), "route": "dba", "hours": "forever"},
                             follow_redirects=True)
        self.assertIn("무기한", r.get_data(as_text=True))
        self.assertTrue(self.core.NOTIFIER.route("dba").store.route_muted())
        self.client.post("/settings/notify/mute-route", data={"csrf": self.csrf(), "route": "dba", "hours": "off"})
        self.assertFalse(self.core.NOTIFIER.route("dba").store.route_muted())
        self.assertEqual(self.client.post("/settings/notify/mute", data={"csrf": self.csrf(), "route": "dba", "key": "k",
                                                                          "hours": "5"}).status_code, 400)   # 목록에 없는 기간
        self.assertEqual(self.client.post("/settings/notify/mute", data={"route": "dba", "key": "k", "hours": "1"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
