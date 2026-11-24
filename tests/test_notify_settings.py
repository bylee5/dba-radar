"""사이트에서 알림 설정: 알림 만들기 · 고치기 · 끄기 · 지우기, Slack 대상, 공통 설정, 예전 설정 바꾸기,
저장 · 즉시 반영 · 미리보기 · 기록 초기화 · 화면 (＋ 알림 만들기 버튼 · CSRF · 보기 전용)."""
import json
import os
import re
import tempfile
import time
import unittest
from unittest import mock

from werkzeug.datastructures import MultiDict

from tests import ROOT  # noqa: F401
from tests.helpers import data_alert, metric_alert, notify_conf, snap
from dbaradar.notify import Notifier, config


def dest_form(**kw):
    base = {"r0_name": "dba", "r0_old": "", "r0_webhook_env": "SLACK_DBA", "r0_channel": "#dba", "r0_enabled": "1",
            "r1_name": "", "r1_webhook_env": "SLACK_WEBHOOK_URL"}          # 비어 있는 '새 대상' 줄은 무시
    base.update(kw)
    return MultiDict({k: v for k, v in base.items() if v is not None})


def alert_form(pairs=None, **kw):
    base = {"item": "metric:cpu", "threshold": "80", "op": ">=", "minutes": "10", "severity": "warn", "accounts": "*",
            "enabled": "1", "dest": "dba"}
    base.update(kw)
    md = MultiDict({k: v for k, v in base.items() if v is not None})
    for k, v in pairs or []:
        md.add(k, v)
    return md


CONF = {"slack": [{"name": "dba", "webhook_env": "SLACK_DBA"}, {"name": "oncall", "webhook_env": "SLACK_ONCALL"}], "alerts": []}


class AlertFormTest(unittest.TestCase):
    def test_metric_alert(self):
        a, errors = config.alert_from_form(alert_form(kind_RDS="1", kind_Aurora="1", accounts="prod-*, stg"), CONF)
        self.assertEqual(errors, [])
        self.assertEqual((a["id"], a["name"], a["source"], a["metric"], a["threshold"], a["minutes"]),
                         ("cpu80", "CPU 사용률 80% 이상", "metric", "cpu", 80.0, 10))
        self.assertEqual((a["kinds"], a["accounts"], a["destinations"]), (["RDS", "Aurora"], ["prod-*", "stg"], ["dba"]))
        self.assertNotIn("repeat_hours", a)                                    # 비우면 공통 따름

    def test_all_kinds_means_no_filter(self):
        kinds = {f"kind_{k}": "1" for k in ("RDS", "Aurora", "DocDB", "Neptune", "EC2")}
        a, _ = config.alert_from_form(alert_form(**kinds), CONF)
        self.assertEqual(a["kinds"], [])

    def test_data_alert_with_options_and_policy(self):
        f = alert_form([("opt_changes", "created"), ("opt_changes", "deleted"), ("dest", "oncall")], item="data:inventory",
                       name="서버 추가 · 삭제", min_severity="warn", p_repeat="1", p_resolved="0", p_quiet="custom",
                       p_qs="23:00", p_qe="08:00")
        a, errors = config.alert_from_form(f, CONF)
        self.assertEqual(errors, [])
        self.assertEqual((a["id"], a["topic"], a["options"], a["min_severity"]), ("inventory", "inventory",
                                                                                  {"changes": ["created", "deleted"]}, "warn"))
        self.assertEqual((a["repeat_hours"], a["resolved"], a["quiet_hours"]), (1.0, False, "23:00-08:00"))
        self.assertEqual(a["destinations"], ["dba", "oncall"])

    def test_events_categories_may_be_empty(self):
        a, errors = config.alert_from_form(alert_form(item="data:events"), CONF)
        self.assertEqual((errors, a["options"]), ([], {"categories": []}))   # 비우면 전부

    def test_errors(self):
        cases = [dict(item=""), dict(item="metric:nope"), dict(threshold="x"), dict(threshold="120"), dict(minutes="3"),
                 dict(dest=None), dict(item="data:replication"), dict(p_repeat="7"), dict(p_quiet="custom", p_qs="23:00")]
        for kw in cases:
            with self.subTest(kw=kw):
                _, errors = config.alert_from_form(alert_form(**kw), CONF)
                self.assertTrue(errors, kw)

    def test_no_destinations_yet_is_allowed(self):
        _, errors = config.alert_from_form(alert_form(dest=None), {"slack": [], "alerts": []})
        self.assertEqual(errors, [])                                           # Slack 대상을 나중에 추가해도 됨

    def test_unique_ids_and_edit(self):
        conf = config.upsert_alert(CONF, metric_alert("cpu", 80, aid="cpu80"))
        a, _ = config.alert_from_form(alert_form(), conf)
        self.assertEqual(a["id"], "cpu80-2")
        a, errors = config.alert_from_form(alert_form(id="cpu80", threshold="90"), conf)
        self.assertEqual((errors, a["id"]), ([], "cpu80"))
        conf = config.upsert_alert(conf, a)
        self.assertEqual([(x["id"], x["threshold"]) for x in conf["alerts"]], [("cpu80", 90.0)])
        _, errors = config.alert_from_form(alert_form(id="gone"), conf)
        self.assertTrue(errors)

    def test_toggle_and_delete(self):
        conf = config.upsert_alert(CONF, data_alert("events"))
        conf, ok = config.toggle_alert(conf, "events", False)
        self.assertEqual((ok, conf["alerts"][0]["enabled"]), (True, False))
        conf, ok = config.delete_alert(conf, "events")
        self.assertEqual((ok, conf["alerts"]), (True, []))
        self.assertFalse(config.delete_alert(conf, "events")[1])


class DestinationsFormTest(unittest.TestCase):
    def test_valid_and_rename_propagates(self):
        conf = {**CONF, "alerts": [data_alert("events", dest=("dba", "oncall"))]}
        new, errors = config.destinations_from_form(dest_form(r0_old="dba", r0_name="dba2"), conf)
        self.assertEqual(errors, [])
        self.assertEqual(new["slack"], [{"name": "dba2", "webhook_env": "SLACK_DBA", "channel": "#dba", "enabled": True}])
        self.assertEqual(new["alerts"][0]["destinations"], ["dba2"])          # 이름 변경 반영 · 지운 대상(oncall)은 빠짐

    def test_rejects_webhook_url(self):
        new, errors = config.destinations_from_form(dest_form(r0_webhook_env="https://hooks.slack.com/services/AAA/BBB"), CONF)
        self.assertTrue(any("웹훅 주소를 직접 넣지" in e for e in errors), errors)
        self.assertEqual(new["slack"][0]["webhook_env"], "")                 # 비밀값을 되돌려 보여주지 않음

    def test_other_errors(self):
        for kw in (dict(r0_webhook_env="bad-name"), dict(r0_name="한글이름"), dict(r0_channel="#한글"), dict(r1_name="dba")):
            with self.subTest(kw=kw):
                self.assertTrue(config.destinations_from_form(dest_form(**kw), CONF)[1])

    def test_delete_and_pause(self):
        self.assertEqual(config.destinations_from_form(dest_form(r0_delete="1"), CONF)[0]["slack"], [])
        self.assertFalse(config.destinations_from_form(dest_form(r0_enabled=None), CONF)[0]["slack"][0]["enabled"])


class CommonFormTest(unittest.TestCase):
    def test_valid(self):
        f = MultiDict({"base_url": "https://radar.example/", "repeat_hours": "12", "resolved": "1", "max_items": "10",
                       "quiet_start": "23:00", "quiet_end": "08:00", "metric_interval_minutes": "5", "metric_logs_enabled": "1",
                       "metric_logs_lines": "3"})
        conf, errors = config.common_from_form(f, CONF)
        self.assertEqual(errors, [])
        self.assertEqual((conf["base_url"], conf["repeat_hours"], conf["quiet_hours"], conf["metric_interval_minutes"]),
                         ("https://radar.example", 12.0, "23:00-08:00", 5))
        self.assertEqual(conf["metric_logs"], {"enabled": True, "lines": 3, "mask": False})
        self.assertEqual(conf["slack"], CONF["slack"])                        # 다른 설정은 그대로

    def test_errors(self):
        for kw in ({"base_url": "ftp://x"}, {"repeat_hours": "5"}, {"max_items": "99"}, {"metric_interval_minutes": "7"},
                   {"quiet_start": "23:00"}, {"metric_logs_lines": "4"}):
            with self.subTest(kw=kw):
                self.assertTrue(config.common_from_form(MultiDict(kw), CONF)[1])


class MigrateTest(unittest.TestCase):
    def test_legacy_routes_and_rules(self):
        legacy = {"repeat_hours": 6,
                  "slack": [{"name": "dba", "webhook_env": "A", "events": ["replication", "checks", "metrics"], "min_severity": "warn"},
                            {"name": "ops", "webhook_env": "B", "events": ["changes"], "accounts": ["prod-*"], "channel": "#ops"}],
                  "rules": [{"id": "cpu80", "name": "CPU", "metric": "cpu", "op": ">=", "threshold": 80, "minutes": 10,
                             "enabled": True, "repeat_hours": 1}],
                  "event_policies": {"replication": {"repeat_hours": 0.5}}}
        conf = config.normalize(legacy)
        by = {a["id"]: a for a in conf["alerts"]}
        self.assertEqual(set(by), {"replication", "recommendations", "inventory", "db_config", "domain", "cpu80"})
        self.assertEqual((by["replication"]["destinations"], by["replication"]["min_severity"], by["replication"]["repeat_hours"]),
                         (["dba"], "warn", 0.5))
        self.assertEqual(by["recommendations"]["options"], {"sources": ["checks"]})   # 예전 '점검' = 자체 점검
        self.assertEqual((by["inventory"]["destinations"], by["inventory"]["accounts"]), (["ops"], ["prod-*"]))
        self.assertEqual((by["cpu80"]["source"], by["cpu80"]["destinations"], by["cpu80"]["repeat_hours"]), ("metric", ["dba"], 1))
        self.assertEqual(conf["slack"][1], {"name": "ops", "webhook_env": "B", "channel": "#ops", "enabled": True})
        self.assertNotIn("rules", conf)
        self.assertEqual(conf["repeat_hours"], 6)

    def test_new_format_untouched(self):
        conf = notify_conf(data_alert("events"))
        self.assertEqual(config.normalize(conf)["alerts"], conf["alerts"])


class NotifierSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.cfg = {"notify": notify_conf(data_alert("replication"), routes=("cfg",), env="X") | {"repeat_hours": 24}}
        self.cfg["notify"]["alerts"][0]["destinations"] = ["cfg"]
        self.n = Notifier(self.cfg, self.tmp.name, sender=lambda u, p: self.sent.append(p))

    def tearDown(self):
        self.tmp.cleanup()

    def test_site_settings_override_config_and_persist(self):
        self.assertEqual((self.n.source, [r.name for r in self.n.routes]), ("config", ["cfg"]))
        self.n.reconfigure({**notify_conf(data_alert("events")), "repeat_hours": 12}, "tester")
        self.assertEqual((self.n.source, [r.name for r in self.n.routes], self.n.repeat_hours), ("site", ["dba"], 12))
        again = Notifier(self.cfg, self.tmp.name)                              # 재시작해도 사이트 설정 유지
        self.assertEqual((again.source, [a["id"] for a in again.alerts]), ("site", ["events"]))
        self.assertEqual(config.meta(self.tmp.name)["updated_by"], "tester")
        self.n.revert_to_config()
        self.assertEqual((self.n.source, [r.name for r in self.n.routes]), ("config", ["cfg"]))

    def test_preview_does_not_send_or_record(self):
        task = {"kind": "task", "account": "prod-1", "region": "r", "id": "t", "status": "failed", "tables_errored": 0}
        p = self.n.preview(snap([], dms=[task]))[0]
        self.assertEqual(p["starting"], [("replication", 1)])                 # 아직 시작 전
        self.n.run(snap([]))                                                   # 기준점 (문제 없음)
        p = self.n.preview(snap([], dms=[task]))[0]
        self.assertEqual([a["key"] for a in p["send"]], ["replication|dms|prod-1|r|t"])
        self.assertEqual(len(self.sent), 1)                                    # 시작 안내 1건뿐 (미리보기는 안 보냄)
        self.assertEqual(self.n.preview(snap([], dms=[task]))[0]["send"][0]["key"], "replication|dms|prod-1|r|t")

    def test_reset_makes_baseline_again(self):
        self.n.run(snap([]))
        self.assertTrue(self.n.route("cfg").store.scope_ready("alert:replication"))
        self.assertTrue(self.n.reset("cfg"))
        self.assertFalse(self.n.route("cfg").store.scope_ready("alert:replication"))
        self.assertFalse(self.n.reset("nope"))

    def test_status_rows(self):
        self.n.reconfigure(notify_conf(data_alert("replication"), data_alert("inventory"), data_alert("events", enabled=False),
                                       metric_alert("cpu", 80)))
        task = {"kind": "task", "account": "a", "region": "r", "id": "t", "status": "failed", "tables_errored": 0}
        rows = {r["id"]: r for r in self.n.status(snap([], dms=[task]))}
        self.assertEqual((rows["replication"]["state"], rows["replication"]["count"]), ("problem", 1))
        self.assertEqual((rows["inventory"]["state"], rows["inventory"]["note"]), ("info", "최근 24시간 0건"))
        self.assertEqual((rows["events"]["state"], rows["events"]["note"]), ("off", "꺼짐"))
        self.assertEqual(rows["cpu80"]["state"], "pending")                    # 지표는 점검 전
        self.assertEqual(rows["cpu80"]["condition"], "CPU 사용률 80% 이상 · 최근 10분 평균")


class SettingsPageTest(unittest.TestCase):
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
        from dbaradar.web import core
        cls.core = core

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def setUp(self):
        self.core.NOTIFIER.revert_to_config()                                  # 테스트마다 빈 설정에서 시작

    def csrf(self):
        body = self.client.get("/settings/notify").get_data(as_text=True)
        return re.search(r'name="csrf" value="([0-9a-f]+)"', body).group(1)

    def post(self, url, data=None, **kw):
        md = MultiDict(data or {})
        md["csrf"] = self.csrf()
        return self.client.post(url, data=md, **kw)

    def add_dest(self):
        return self.post("/settings/notify/destinations", dest_form())

    def test_page_button_and_menu(self):
        body = self.client.get("/settings/notify").get_data(as_text=True)
        self.assertIn('id="new-alert"', body)                                  # ＋ 알림 만들기 버튼
        self.assertIn("아직 만든 알림이 없습니다", body)
        self.assertIn("item=metric:cpu", body)                               # 항목 바로가기
        self.assertIn("데모 모드에서는 Slack 으로 보내지 않고", body)
        self.assertNotIn('class="filterbar"', body)
        self.assertIn("알림 설정", self.client.get("/").get_data(as_text=True))

    def test_new_alert_page_lists_items(self):
        body = self.client.get("/settings/notify/alert").get_data(as_text=True)
        for t in ("CloudWatch 지표", "데이터 수집 항목", "CPU 사용률", "디스크 사용률", "메모리 사용률", "IOPS", "네트워크",
                  "DMS · DTS 복제", "내부 도메인 변경", "DB 인벤토리 서버 추가 · 삭제", "이벤트", "권장사항", "받는 곳"):
            self.assertIn(t, body)
        self.assertIn("아직 Slack 대상이 없습니다", body)
        self.assertNotIn('class="filterbar"', body)
        body = self.client.get("/settings/notify/alert?item=data:events").get_data(as_text=True)
        self.assertIn('value="data:events" checked', body)
        self.assertRegex(body, r'name="opt_categories" value="failure" checked')   # 기본 범주

    def test_create_edit_toggle_delete(self):
        self.add_dest()
        r = self.post("/settings/notify/alert", alert_form(kind_RDS="1"), follow_redirects=True)
        body = r.get_data(as_text=True)
        self.assertIn("CPU 사용률 80% 이상", body)
        self.assertIn("을 만들었습니다", body)
        self.assertNotRegex(body, r'href="/[a-z_]*?[^"]*ok=')                     # 안내 문구가 메뉴 링크로 따라가지 않음
        self.assertIn("⌛ 점검 전", body)
        saved = json.load(open(os.path.join("data", "demo", "notify-settings.json"), encoding="utf-8"))
        self.assertEqual(saved["notify"]["alerts"][0]["id"], "cpu80")
        self.assertFalse(os.path.exists(os.path.join("data", "notify-settings.json")))   # 데모는 실제 설정과 분리
        edit = self.client.get("/settings/notify/alert?id=cpu80").get_data(as_text=True)
        self.assertIn("알림 고치기", edit)
        self.assertIn('value="metric:cpu" checked', edit)
        self.post("/settings/notify/alert", alert_form(id="cpu80", threshold="90", name="CPU 높음"))
        self.assertEqual((self.core.NOTIFIER.alert("cpu80")["threshold"], self.core.NOTIFIER.alert("cpu80")["name"]), (90.0, "CPU 높음"))
        r = self.post("/settings/notify/alert/toggle", {"id": "cpu80", "on": "0"}, follow_redirects=True)
        self.assertIn("껐습니다", r.get_data(as_text=True))
        self.assertFalse(self.core.NOTIFIER.alert("cpu80")["enabled"])
        r = self.post("/settings/notify/alert/delete", {"id": "cpu80"}, follow_redirects=True)
        self.assertIn("지웠습니다", r.get_data(as_text=True))
        self.assertEqual(self.core.NOTIFIER.alerts, [])

    def test_change_item_gets_new_id(self):
        self.add_dest()
        self.post("/settings/notify/alert", alert_form())
        self.post("/settings/notify/alert", alert_form(id="cpu80", item="data:replication",
                                                       pairs=None, **{"opt_sources": "dms"}))
        self.assertEqual([a["id"] for a in self.core.NOTIFIER.alerts], ["replication"])

    def test_data_alert_status_on_page(self):
        self.add_dest()
        self.post("/settings/notify/alert", alert_form([("opt_sources", "dms"), ("opt_sources", "dts")], item="data:replication",
                                                       p_repeat="1"))
        body = self.client.get("/settings/notify").get_data(as_text=True)
        self.assertIn("● 문제", body)                                           # 데모의 DMS 오류 작업
        self.assertIn("반복 1시간", body)
        self.assertIn("/settings/notify/alert?id=replication", body)
        dash = self.client.get("/").get_data(as_text=True)
        self.assertIn("알림 상태", dash)
        self.assertIn("/settings/notify#alerts", dash)

    def test_alert_form_errors_rerender(self):
        self.add_dest()
        r = self.post("/settings/notify/alert", alert_form(threshold="150"))
        self.assertEqual(r.status_code, 400)
        body = r.get_data(as_text=True)
        self.assertIn("저장하지 않았습니다", body)
        self.assertIn('value="metric:cpu" checked', body)                      # 입력한 값 유지
        self.assertEqual(self.core.NOTIFIER.alerts, [])

    def test_destinations_common_test_reset_revert(self):
        r = self.add_dest()
        self.assertEqual(r.status_code, 302)
        body = self.client.get("/settings/notify").get_data(as_text=True)
        self.assertIn('value="dba"', body)
        self.assertIn("✗ 없음", body)                                         # 환경변수 SLACK_DBA 없음 (값은 표시 안 함)
        r = self.post("/settings/notify", {"repeat_hours": "6", "resolved": "1", "max_items": "20", "metric_interval_minutes": "10",
                                           "metric_logs_lines": "5"}, follow_redirects=True)
        self.assertIn("공통 설정을 저장했습니다", r.get_data(as_text=True))
        self.assertEqual(self.core.NOTIFIER.repeat_hours, 6)
        self.assertEqual([r.name for r in self.core.NOTIFIER.routes], ["dba"])   # 공통 저장이 대상을 지우지 않음
        r = self.post("/settings/notify/test", {"route": "dba"}, follow_redirects=True)
        self.assertIn("테스트 실패", r.get_data(as_text=True))
        r = self.post("/settings/notify/reset", {"route": "dba"}, follow_redirects=True)
        self.assertIn("반복 방지 기록을 지웠습니다", r.get_data(as_text=True))
        r = self.post("/settings/notify/revert", follow_redirects=True)
        self.assertIn("config.yaml 의 notify: 설정으로 돌아갔습니다", r.get_data(as_text=True))

    def test_invalid_destination_shows_errors_and_keeps_old(self):
        before = dict(self.core.NOTIFIER.conf)
        r = self.post("/settings/notify/destinations", dest_form(r0_webhook_env="https://hooks.slack.com/x"))
        self.assertEqual(r.status_code, 400)
        body = r.get_data(as_text=True)
        self.assertIn("웹훅 주소를 직접 넣지", body)
        self.assertNotIn("hooks.slack.com/x", body)                            # 잘못 넣은 주소를 화면에 되돌려 보여주지 않음
        self.assertEqual(self.core.NOTIFIER.conf, before)

    def test_post_requires_csrf(self):
        for url in ("/settings/notify", "/settings/notify/alert", "/settings/notify/destinations", "/settings/notify/alert/delete"):
            self.assertEqual(self.client.post(url, data={}).status_code, 400, url)

    def test_read_only_when_web_edit_false(self):
        settings = self.A.svc().settings
        with mock.patch.dict(settings, {"notify": {"web_edit": False}}):
            body = self.client.get("/settings/notify").get_data(as_text=True)
            self.assertIn("보기만 할 수 있습니다", body)
            self.assertNotIn('id="new-alert"', body)
            self.assertEqual(self.post("/settings/notify/alert", alert_form()).status_code, 403)


if __name__ == "__main__":
    unittest.main()
