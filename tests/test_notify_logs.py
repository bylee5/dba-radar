"""지표 알림: 기본 꺼짐 · 그 시간대 오류 로그 / 슬로 쿼리 첨부 (가짜 CloudWatch Logs)."""
import os
import tempfile
import unittest
from datetime import datetime, timezone

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.notify import Notifier, logs_attach, metrics
from tests.test_notify_metrics import FakeAcct, FakeCW, rds

NOW = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)
MYSQL_SLOW = """# Time: 2026-11-23T02:55:00.1Z
# User@Host: app[app] @  [10.1.2.3]  Id: 77
# Query_time: 12.5  Lock_time: 0.0 Rows_sent: 1  Rows_examined: 2500000
SET timestamp=1763866500;
SELECT * FROM orders WHERE email = 'kim@example.com' AND amount > 1000;"""


def ev(msg, minute=55):
    t = datetime(2026, 11, 23, 2, minute, tzinfo=timezone.utc)
    return {"ts": int(t.timestamp() * 1000), "time": t, "message": msg, "stream": "s"}


class FakeLogs:
    def __init__(self, data):
        self.data, self.calls = data, []

    def __call__(self, acct, region, group, stream, minutes, pattern, limit, start_ms=None, end_ms=None):
        self.calls.append((group, pattern, start_ms, end_ms))
        self.streams = getattr(self, "streams", []) + [stream]
        v = self.data.get((group, pattern))
        if isinstance(v, Exception):
            raise v
        return list(v or [])


def lg(name, log_type):
    return {"name": name, "log_type": log_type}


class DefaultsOffTest(unittest.TestCase):
    def test_all_default_rules_off(self):
        self.assertTrue(metrics.DEFAULT_RULES)
        self.assertFalse(any(r["enabled"] for r in metrics.DEFAULT_RULES))

    def test_no_cloudwatch_until_a_rule_is_on(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            n = Notifier({"notify": {"slack": [{"name": "a", "webhook_env": "X", "events": ["metrics"]}]}}, d)
            self.assertFalse(n.metrics_enabled)                                         # 경로는 있어도 규칙이 모두 꺼짐
            self.assertEqual(n.run_metrics(snap([rds("a")]), lambda name: self.fail("CloudWatch 를 조회하면 안 됨")), [])


class ParseTest(unittest.TestCase):
    def test_mask_sql(self):
        self.assertEqual(logs_attach.mask_sql("SELECT * FROM t WHERE a = 'x''y' AND b = 10 AND c IN (1, 2.5) AND t2.c3 = \"z\""),
                         "SELECT * FROM t WHERE a = '?' AND b = N AND c IN (N, N) AND t2.c3 = '?'")

    def test_summarize_mysql_slow(self):
        secs, line = logs_attach.summarize_slow(MYSQL_SLOW, mask=True)
        self.assertEqual(secs, 12.5)
        self.assertTrue(line.startswith("12.5s · rows 2,500,000 · SELECT * FROM orders WHERE email = '?'"))
        self.assertNotIn("10.1.2.3", line)                                              # 접속자 IP 줄 제외
        self.assertNotIn("kim@example.com", line)
        _, raw = logs_attach.summarize_slow(MYSQL_SLOW, mask=False)
        self.assertIn("kim@example.com", raw)

    def test_summarize_pg_duration(self):
        secs, line = logs_attach.summarize_slow(
            "2026-11-23 02:55:01 UTC:10.0.0.5(5432):app@db:[123]:LOG:  duration: 3456.7 ms  statement: SELECT 1 FROM t WHERE id = 42", True)
        self.assertAlmostEqual(secs, 3.4567)
        self.assertIn("SELECT N FROM t WHERE id = N", line)

    def test_groups_for_aurora_member_includes_cluster(self):
        cl = db(kind="Aurora", ident="c1", role="cluster", log_groups=[lg("/aws/rds/cluster/c1/error", "error"),
                                                                          lg("/aws/rds/cluster/c1/slowquery", "slowquery")])
        m = db(kind="Aurora", ident="c1-1", cluster_id="c1", log_groups=[])
        got = logs_attach.groups_for(m, snap([cl, m]))
        self.assertEqual([(g["name"], g.get("stream")) for g in got],
                         [("/aws/rds/cluster/c1/error", "c1-1"), ("/aws/rds/cluster/c1/slowquery", "c1-1")])  # 자기 스트림만
        own = db(kind="RDS", ident="r1", log_groups=[lg("/aws/rds/instance/r1/error", "error")])
        self.assertIsNone(logs_attach.groups_for(own, snap([own]))[0].get("stream"))           # 인스턴스 로그 그룹은 전체


class FetchContextTest(unittest.TestCase):
    def test_errors_and_slow_top_n(self):
        groups = [lg("/aws/rds/instance/a/error", "error"), lg("/aws/rds/instance/a/slowquery", "slowquery"),
                  lg("/aws/rds/instance/a/general", "general")]                            # general 은 보지 않음
        slow = [ev(MYSQL_SLOW.replace("12.5", str(t))) for t in (2.0, 30.0, 5.0, 1.0)]
        fake = FakeLogs({("/aws/rds/instance/a/error", logs_attach.MYSQL_ERR):
                         [ev(f"2026-11-23T02:5{i}:00Z 9 [ERROR] [MY-0] Aborted connection {i}") for i in range(4)],
                         ("/aws/rds/instance/a/slowquery", ""): slow})
        ctx = logs_attach.fetch_context(None, "r", groups, 10, {"lines": 2, "mask": True}, fake, NOW)
        self.assertEqual((ctx["errors_total"], len(ctx["errors"]), ctx["slow_total"]), (4, 2, 4))
        self.assertTrue(ctx["slow"][0].startswith("30.0s") and ctx["slow"][1].startswith("5.0s"))   # 쿼리 시간 긴 순
        self.assertEqual({c[0] for c in fake.calls}, {"/aws/rds/instance/a/error", "/aws/rds/instance/a/slowquery"})
        start_ms, end_ms = fake.calls[0][2], fake.calls[0][3]
        self.assertEqual((end_ms - start_ms) // 60000, 15)                                 # 평균 기간 10분 + 여유 5분
        text = logs_attach.format_detail(ctx)
        self.assertIn("오류 로그 4건 (11:45~12:00)", text)                                  # 03:00 UTC → 12:00 KST 기준 15분
        self.assertTrue(ctx["errors"][0].startswith("11:5"))                                  # 줄 시각도 KST
        self.assertIn("슬로 쿼리 4건 (쿼리 시간 긴 순)", text)

    def test_postgres_and_failures(self):
        groups = [lg("/aws/rds/instance/p/postgresql", "postgresql"), lg("/aws/rds/instance/x/error", "error")]
        fake = FakeLogs({("/aws/rds/instance/p/postgresql", logs_attach.PG_ERR): [ev("ERROR: deadlock detected")],
                         ("/aws/rds/instance/p/postgresql", "duration"): [ev("LOG: duration: 2000 ms statement: SELECT 1")],
                         ("/aws/rds/instance/x/error", logs_attach.MYSQL_ERR): RuntimeError("AccessDenied")})
        ctx = logs_attach.fetch_context(None, "r", groups, 5, {"lines": 5, "mask": True}, fake, NOW)
        self.assertEqual((ctx["errors_total"], ctx["slow_total"]), (1, 1))
        self.assertEqual(ctx["failed"], ["/aws/rds/instance/x/error: RuntimeError"])
        self.assertIn("로그 조회 실패", logs_attach.format_detail(ctx))

    def test_cluster_stream_is_passed(self):
        fake = FakeLogs({})
        logs_attach.fetch_context(None, "r", [{**lg("/aws/rds/cluster/c1/slowquery", "slowquery"), "stream": "c1-2"}], 10, {}, fake, NOW)
        self.assertEqual(fake.streams, ["c1-2"])

    def test_nothing_found(self):
        ctx = logs_attach.fetch_context(None, "r", [lg("/aws/rds/instance/a/error", "error")], 10, {}, FakeLogs({}), NOW)
        self.assertIn("오류 로그 · 슬로 쿼리 없음", logs_attach.format_detail(ctx))


class NotifierLogsTest(unittest.TestCase):
    RULE = {"id": "cpu80", "name": "CPU 80% 이상", "metric": "cpu", "op": ">=", "threshold": 80, "minutes": 10,
            "severity": "warn", "enabled": True}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.now = [1_000_000.0]
        self.a = rds("a", log_groups=[lg("/aws/rds/instance/a/error", "error"), lg("/aws/rds/instance/a/slowquery", "slowquery")])
        self.fake = FakeLogs({("/aws/rds/instance/a/error", logs_attach.MYSQL_ERR): [ev("[ERROR] Too many connections")],
                              ("/aws/rds/instance/a/slowquery", ""): [ev(MYSQL_SLOW)]})
        self.cw = FakeCW({("CPUUtilization", "a"): 50})

    def tearDown(self):
        self.tmp.cleanup()

    def notifier(self, routes=1, logs=True):
        cfg = {"notify": {"repeat_hours": 24, "rules": [self.RULE], "metric_logs": {"enabled": logs, "lines": 5, "mask": True},
                          "slack": [{"name": f"r{i}", "webhook_env": "X", "events": ["metrics"]} for i in range(routes)]}}
        return Notifier(cfg, self.tmp.name, sender=lambda u, p: self.sent.append(p), clock=lambda: self.now[0],
                        log_fetch=self.fake)

    def step(self, n, cpu, hours=0):
        self.now[0] = 1_000_000.0 + hours * 3600
        self.cw.values[("CPUUtilization", "a")] = cpu
        return n.run_metrics(snap([self.a]), lambda name: FakeAcct(self.cw), NOW)

    def test_logs_attached_only_when_sending(self):
        n = self.notifier(routes=2)
        self.step(n, 95)                                                                    # 기준점: 보내지 않음
        self.assertEqual(self.fake.calls, [])                                               # → 로그 조회도 안 함
        n.route("r0").store.data["alerts"].clear()                                          # r0 · r1 모두 새 알림으로
        n.route("r1").store.data["alerts"].clear()
        self.step(n, 96, 0.1)
        self.assertEqual(len(self.sent), 4)                                                 # 시작 안내 2 + 알림 2
        text = self.sent[-1]["text"]
        self.assertIn("> 오류 로그 1건", text)
        self.assertIn("Too many connections", text)
        self.assertIn("> 슬로 쿼리 1건", text)
        self.assertIn("12.5s · rows 2,500,000", text)
        self.assertNotIn("kim@example.com", text)                                           # 쿼리 값 가림
        self.assertEqual(len(self.fake.calls), 2)                                           # 경로 2개여도 그룹당 한 번
        self.step(n, 97, 0.2)                                                               # 이미 알림 → 조회 안 함
        self.assertEqual(len(self.fake.calls), 2)

    def test_logs_off(self):
        n = self.notifier(logs=False)
        self.step(n, 50)
        self.step(n, 95, 0.1)
        self.assertEqual(self.fake.calls, [])
        self.assertNotIn("오류 로그", self.sent[-1]["text"])

    def test_db_without_log_groups(self):
        self.a["log_groups"] = []
        n = self.notifier()
        self.step(n, 50)
        self.step(n, 95, 0.1)
        self.assertIn("로그 그룹 없음", self.sent[-1]["text"])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- 엔진별 로그 (실제 계정에서 본 형식)
class EngineProfilesTest(unittest.TestCase):
    ORACLE = ("2026-11-21T23:09:18.566885+09:00\nErrors in file /rdsdbdata/log/diag/rdbms/orcl_a/ORCL/trace/ORCL_j002.trc:\n"
              "ORA-12012: error on auto execute of job \"SYS\".\"X\"\nORA-38153: Software edition is incompatible")
    DOCDB = ('{"op":"query","ns":"shop.orders","command":{"find":"orders","filter":{"email":"kim@example.com","amt":{"$gt":1000}}},'
             '"millis":2345,"docsExamined":500000}')

    def test_kind_by_log_type(self):
        k = lambda t: logs_attach._kind({"name": f"/aws/rds/instance/x/{t}", "log_type": t})  # noqa: E731
        self.assertEqual([k(t) for t in ("error", "slowquery", "postgresql", "alert", "profiler")],
                         ["error", "slow", "error", "error", "slow"])
        for t in ("general", "audit", "listener", "agent", "rds-events"):
            self.assertIsNone(k(t), t)                                                  # 읽지 않는 로그
        self.assertEqual(logs_attach._kind({"name": "/ec2/db/prod-legacy-mysql01/mysql-slow"}), "slow")
        self.assertEqual(logs_attach._kind({"name": "/ec2/db/prod-legacy-mysql01/mysqld.err"}), "error")

    def test_error_filter_by_engine(self):
        p = logs_attach.error_pattern
        self.assertEqual(p({"name": "g", "log_type": "error"}, "mysql"), logs_attach.MYSQL_ERR)
        self.assertEqual(p({"name": "g", "log_type": "error"}, "aurora-mysql"), logs_attach.MYSQL_ERR)
        self.assertEqual(p({"name": "g", "log_type": "error"}, "sqlserver-se"), logs_attach.MSSQL_ERR)
        self.assertEqual(p({"name": "g", "log_type": "postgresql"}, "postgres"), logs_attach.PG_ERR)
        self.assertEqual(p({"name": "g", "log_type": "alert"}, "oracle-se2"), logs_attach.ORACLE_ERR)
        self.assertNotIn("Note", logs_attach.MYSQL_ERR)                                 # MySQL [Note] 제외

    def test_oracle_alert_multiline(self):
        fake = FakeLogs({("/aws/rds/instance/o/alert", logs_attach.ORACLE_ERR): [ev(self.ORACLE)]})
        ctx = logs_attach.fetch_context(None, "r", [lg("/aws/rds/instance/o/alert", "alert")], 10, {}, fake, NOW, engine="oracle-se2")
        self.assertEqual(ctx["errors_total"], 1)
        self.assertIn("Errors in file", ctx["errors"][0])                              # 시각만 있는 첫 줄은 건너뜀
        self.assertIn("ORA-12012", ctx["errors"][0])
        self.assertIn("슬로 쿼리 로그를 CloudWatch 로 내보내지 않음", logs_attach.format_detail(ctx))

    def test_sqlserver(self):
        line = "2026-11-20 05:31:55.65 Logon       Error: 18456, Severity: 14, State: 38."
        fake = FakeLogs({("/aws/rds/instance/s/error", logs_attach.MSSQL_ERR): [ev(line)]})
        ctx = logs_attach.fetch_context(None, "r", [lg("/aws/rds/instance/s/error", "error"), lg("/aws/rds/instance/s/agent", "agent")],
                                        10, {}, fake, NOW, engine="sqlserver-se")
        self.assertEqual((ctx["errors_total"], [c[0] for c in fake.calls]), (1, ["/aws/rds/instance/s/error"]))  # agent 는 안 읽음
        self.assertIn("Error: 18456", ctx["errors"][0])

    def test_docdb_profiler_json(self):
        secs, line = logs_attach.summarize_slow(self.DOCDB, mask=True)
        self.assertAlmostEqual(secs, 2.345)
        self.assertIn("docs 500,000", line)
        self.assertIn("query shop.orders", line)
        self.assertNotIn("kim@example.com", line)
        self.assertIn('"$gt": "N"', line)                                               # 연산자는 남기고 값만 가림
        fake = FakeLogs({("/aws/docdb/c1/profiler", ""): [ev(self.DOCDB)]})
        ctx = logs_attach.fetch_context(None, "r", [lg("/aws/docdb/c1/profiler", "profiler"), lg("/aws/docdb/c1/audit", "audit")],
                                        10, {}, fake, NOW, engine="docdb")
        self.assertEqual((ctx["slow_total"], len(fake.calls)), (1, 1))

    def test_postgres_slow_hint(self):
        ctx = logs_attach.fetch_context(None, "r", [lg("/aws/rds/instance/p/postgresql", "postgresql")], 10, {}, FakeLogs({}),
                                        NOW, engine="postgres")
        self.assertIn("log_min_duration_statement", logs_attach.format_detail(ctx))

    def test_mysql_without_slow_export(self):
        ctx = logs_attach.fetch_context(None, "r", [lg("/aws/rds/instance/m/error", "error")], 10, {}, FakeLogs({}), NOW, engine="mysql")
        self.assertIn("슬로 쿼리 로그 내보내기 꺼짐", logs_attach.format_detail(ctx))
