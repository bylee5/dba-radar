"""알림 항목: S3 · OSS 버킷, Lambda · FC 함수, 로드밸런서, DB 로그 오류."""
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

from werkzeug.datastructures import MultiDict

from tests import ROOT  # noqa: F401
from tests.helpers import data_alert, db, notify_conf, snap
from dbaradar.notify import Notifier, alerts, catalog, config

NOW = datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc)
MS = lambda dt: dt.timestamp() * 1000  # noqa: E731


def bucket(name, **kw):
    return {"account": "aws-main", "region": "ap-northeast-2", "name": name, "public": "blocked", "encryption": "AES256",
            "versioning": "Enabled", **kw}


def fn(name, **kw):
    return {"account": "aws-main", "region": "ap-northeast-2", "name": name, "runtime": "python3.12", "runtime_status": "ok",
            "invocations": 100, "errors": 0, "throttles": 0, "db_links": [], **kw}


def lb(name, healths, scheme="internal", db_ids=(), **kw):
    targets = [{"id": f"i-{i}", "port": 3306, "health": h, "reason": "Health checks failed" if h == "unhealthy" else ""}
               for i, h in enumerate(healths)]
    return {"account": "aws-main", "region": "ap-northeast-2", "lb_name": name, "lb_arn": f"arn:{name}", "lb_type": "network",
            "scheme": scheme, "listeners": ["TCP:3306"], "tg_name": f"{name}-tg", "tg_arn": f"arn:{name}-tg",
            "target_type": "instance", "targets": targets,
            "db_targets": [{**t, "db_key": f"k-{t['id']}", "db_label": f"db-{t['id']}"} for t in targets if t["id"] in db_ids], **kw}


class TopicTest(unittest.TestCase):
    def test_s3_checks(self):
        s = snap([], s3=[bucket("ok"), bucket("pub", public="public"), bucket("open", public="open", encryption="없음"),
                         bucket("nov", versioning="Disabled"), bucket("oss", cloud="ali", public="public")])
        got = {a["key"]: a for a in alerts.s3_alerts(s)}                        # 기본: 공개 · 암호화 없음
        self.assertEqual(set(got), {"s3|aws-main|pub|public", "s3|aws-main|open|no_encryption", "s3|aws-main|oss|public"})
        self.assertEqual(got["s3|aws-main|pub|public"]["severity"], "bad")
        self.assertTrue(got["s3|aws-main|oss|public"]["title"].startswith("[OSS]"))
        keys = [a["key"] for a in alerts.s3_alerts(s, {"checks": ["open", "no_versioning"]})]
        self.assertEqual(sorted(keys), ["s3|aws-main|nov|no_versioning", "s3|aws-main|open|open"])

    def test_lambda_checks(self):
        s = snap([], lambdas=[fn("ok"), fn("err", errors=5), fn("thr", throttles=3), fn("old", runtime="python3.7", runtime_status="deprecated"),
                              fn("dberr", errors=1, db_links=[{"db_key": "k", "db_label": "orders"}]), fn("nometrics", errors=None)])
        got = {a["key"].split("|")[3]: a for a in alerts.lambda_alerts(s)}     # 기본: 오류 · 지원 종료 런타임
        self.assertEqual(set(got), {"err", "old", "dberr"})
        self.assertIn("오류 5회 / 호출 100회", got["err"]["text"])
        self.assertIn("DB orders", got["dberr"]["text"])
        db_only = alerts.lambda_alerts(s, {"checks": ["errors", "throttles"], "scope": ["db"]})
        self.assertEqual([a["key"].split("|")[3] for a in db_only], ["dberr"])
        self.assertEqual(len(alerts.lambda_alerts(s, {"checks": ["throttles"]})), 1)

    def test_lb_checks(self):
        s = snap([], elbs=[lb("web", ["healthy", "unhealthy"]), lb("db", ["unhealthy", "unhealthy"], db_ids=("i-0",)),
                           lb("pub", ["healthy"], scheme="internet-facing", db_ids=("i-0",)), lb("fine", ["healthy"], db_ids=("i-0",))])
        got = {a["key"]: a for a in alerts.lb_alerts(s, {"checks": ["unhealthy", "public_db"], "scope": ["db"]})}
        self.assertEqual(set(got), {"lb|aws-main|ap-northeast-2|arn:db|arn:db-tg", "lbpub|aws-main|ap-northeast-2|arn:pub|arn:pub-tg"})
        unhealthy = got["lb|aws-main|ap-northeast-2|arn:db|arn:db-tg"]
        self.assertEqual((unhealthy["severity"], unhealthy["state"]), ("bad", "unhealthy=2"))     # 전부 비정상 = 심각
        self.assertIn("i-0 (DB db-i-0): unhealthy — Health checks failed", unhealthy["detail"])
        all_lbs = alerts.lb_alerts(s, {"checks": ["unhealthy"], "scope": []})                      # 범위 비우면 DB 와 무관한 LB 도
        self.assertEqual({a["key"].split("|")[3] for a in all_lbs}, {"arn:web", "arn:db"})
        self.assertEqual(next(a for a in all_lbs if "web" in a["key"])["severity"], "warn")

    def test_db_logs_window(self):
        d1, d2, d3 = db(ident="a"), db(ident="b"), db(ident="c")
        summary = {d1["key"]: {"count": 3, "more": False, "last_ts": MS(NOW - timedelta(minutes=10)),
                               "recent": [{"ts": 1, "msg": "[ERROR] Too many connections"}]},
                   d2["key"]: {"count": 9, "more": True, "last_ts": MS(NOW - timedelta(hours=5)), "recent": []},
                   d3["key"]: {"count": 0, "more": False, "last_ts": None, "recent": []}}
        s = snap([d1, d2, d3])
        got = alerts.db_log_alerts(s, summary, {"window": "60"}, NOW)
        self.assertEqual([a["server_label"] for a in got], ["a"])               # 마지막 오류가 1시간 안
        self.assertIn("Too many connections", got[0]["detail"])
        self.assertEqual((got[0]["db_kind"], got[0]["path"].endswith("#sec-logs")), ("RDS", True))
        got = alerts.db_log_alerts(s, summary, {"window": "1440"}, NOW)
        self.assertEqual({a["server_label"]: a["severity"] for a in got}, {"a": "warn", "b": "bad"})   # 100건 이상 = 심각


class NotifierTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent, self.calls = [], []
        self.now = [1_000_000.0]
        self.d = db(ident="orders")
        self.summary = {}

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, *alerts_):
        n = Notifier({"notify": notify_conf(*alerts_, env="X")}, self.tmp.name, sender=lambda u, p: self.sent.append(p),
                     clock=lambda: self.now[0])
        n.db_log_source = lambda s, fetch: (self.calls.append(fetch), self.summary)[1]
        return n

    def test_db_logs_flow_and_fetch_only_when_judging(self):
        n = self.make(data_alert("db_logs", options={"window": "60"}))
        s = snap([self.d])
        n.run(s, None, NOW)                                                     # 기준점
        self.summary = {self.d["key"]: {"count": 2, "more": False, "last_ts": MS(NOW), "recent": [{"ts": 1, "msg": "ERR x"}]}}
        self.now[0] += 600
        r = n.run(s, None, NOW)[0]
        self.assertEqual(r["sent"], 1)
        self.assertIn("ERR x", self.sent[-1]["text"])                          # 최근 오류 줄 첨부
        self.assertTrue(all(self.calls))                                        # 판정 때는 새로 조회
        self.calls.clear()
        rows = n.status(s, None, NOW)
        n.preview(s, None, NOW)
        self.assertEqual((rows[0]["state"], self.calls and not any(self.calls)), ("problem", True))   # 화면은 저장된 값만
        self.summary = {}
        self.now[0] += 600
        self.assertEqual(n.run(s, None, NOW)[0]["resolved"], 1)                 # 오류가 멈추면 해소

    def test_db_logs_source_not_called_for_other_topics(self):
        n = self.make(data_alert("s3"), data_alert("lambda"), data_alert("lb"))
        n.run(snap([self.d], s3=[bucket("pub", public="public")]), None, NOW)
        self.assertEqual(self.calls, [])                                        # 로그 조회 비용은 DB 로그 알림만

    def test_server_options(self):
        n = self.make(data_alert("s3"), data_alert("lambda"), data_alert("lb"))
        s = snap([], s3=[bucket("b1")], lambdas=[fn("f1")], elbs=[lb("l1", ["healthy"]), lb("l1", ["healthy"], tg_name="x")])
        self.assertEqual(n.server_options("alert:s3", s), [("s3:aws-main:b1", "b1 (aws-main)")])
        self.assertEqual([k for k, _ in n.server_options("alert:lambda", s)], ["fn:aws-main:ap-northeast-2:f1"])
        self.assertEqual([k for k, _ in n.server_options("alert:lb", s)], ["lb:aws-main:ap-northeast-2:l1"])   # 대상 그룹이 여러 개여도 LB 하나


class FormTest(unittest.TestCase):
    CONF = {"slack": [{"name": "dba", "webhook_env": "X"}], "alerts": []}

    def form(self, item, pairs=(), **kw):
        md = MultiDict({"item": item, "accounts": "*", "enabled": "1", "dest": "dba", **kw})
        for k, v in pairs:
            md.add(k, v)
        return md

    def test_db_logs_window_select(self):
        a, errors = config.alert_from_form(self.form("data:db_logs", opt_window="15"), self.CONF)
        self.assertEqual((errors, a["options"]), ([], {"window": "15"}))
        self.assertEqual(catalog.condition_text(a), "마지막 오류가 최근 15분 안")
        _, errors = config.alert_from_form(self.form("data:db_logs", opt_window="7"), self.CONF)
        self.assertTrue(errors)

    def test_scope_may_be_empty_but_checks_required(self):
        a, errors = config.alert_from_form(self.form("data:lb", [("opt_checks", "unhealthy")]), self.CONF)
        self.assertEqual((errors, a["options"]), ([], {"checks": ["unhealthy"], "scope": []}))
        _, errors = config.alert_from_form(self.form("data:s3"), self.CONF)
        self.assertTrue(any("점검" in e for e in errors))

    def test_catalog_lists_new_topics(self):
        for t in ("s3", "lambda", "lb", "db_logs"):
            self.assertIn(t, catalog.DATA_MAIN)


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

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def test_new_items_on_page(self):
        body = self.client.get("/settings/notify/alert").get_data(as_text=True)
        for t in ("S3 · OSS 버킷", "Lambda · FC 함수", "로드밸런서", "DB 로그 오류"):
            self.assertIn(t, body)
        body = self.client.get("/settings/notify/alert?item=data:db_logs").get_data(as_text=True)
        self.assertRegex(body, r'name="opt_window">.*<option value="60" selected>최근 1시간 안')
        body = self.client.get("/settings/notify/alert?item=data:lb").get_data(as_text=True)
        self.assertIn('name="opt_scope" value="db" checked', body)              # 기본: DB 로 연결된 대상 그룹만
        self.assertIsNotNone(re.search(r'name="opt_checks" value="public_db" checked', body))


if __name__ == "__main__":
    unittest.main()
