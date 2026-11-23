"""사이트에서 알림 설정: 입력 검증 · 저장 · 즉시 반영 · 미리보기 · 기록 초기화 · 화면 (CSRF · 보기 전용)."""
import json
import os
import re
import tempfile
import time
import unittest
from unittest import mock

from werkzeug.datastructures import MultiDict

from tests import ROOT  # noqa: F401
from tests.helpers import snap
from dbaradar.notify import Notifier, config


def form(**kw):
    base = {"base_url": "https://radar.example", "repeat_hours": "12", "resolved": "1", "max_items": "10",
            "r0_name": "dba", "r0_webhook_env": "SLACK_DBA", "r0_ev_replication": "1", "r0_ev_changes": "1",
            "r0_min_severity": "warn", "r0_accounts": "prod-*, stg", "r0_enabled": "1",
            "r1_name": "", "r1_webhook_env": "SLACK_WEBHOOK_URL"}          # 비어 있는 '새 경로' 줄은 무시
    base.update(kw)
    return MultiDict({k: v for k, v in base.items() if v is not None})


class FromFormTest(unittest.TestCase):
    def test_valid(self):
        conf, errors = config.from_form(form(quiet_start="23:00", quiet_end="08:00"))
        self.assertEqual(errors, [])
        self.assertEqual(conf["repeat_hours"], 12)
        self.assertEqual(conf["quiet_hours"], "23:00-08:00")
        self.assertEqual(conf["slack"], [{"name": "dba", "webhook_env": "SLACK_DBA", "channel": "", "events": ["changes", "replication"],
                                          "min_severity": "warn", "accounts": ["prod-*", "stg"], "enabled": True}])

    def test_rejects_webhook_url_in_env_field(self):
        _, errors = config.from_form(form(r0_webhook_env="https://hooks.slack.com/services/AAA/BBB"))
        self.assertTrue(any("웹훅 주소를 직접 넣지" in e for e in errors), errors)

    def test_other_errors(self):
        cases = {"base_url": "ftp://x", "repeat_hours": "-1", "max_items": "99", "r0_webhook_env": "bad-name",
                 "r0_ev_replication": None, "r0_name": "한글이름"}
        for k, v in cases.items():
            kw = {k: v}
            if k == "r0_ev_replication":
                kw["r0_ev_changes"] = None
            with self.subTest(field=k):
                _, errors = config.from_form(form(**kw))
                self.assertTrue(errors, k)
        _, errors = config.from_form(form(quiet_start="23:00"))
        self.assertTrue(errors)
        _, errors = config.from_form(form(r1_name="dba"))                       # 이름 중복
        self.assertTrue(any("같은 이름" in e for e in errors))

    def test_delete_and_pause(self):
        conf, _ = config.from_form(form(r0_delete="1"))
        self.assertEqual(conf["slack"], [])
        conf, _ = config.from_form(form(r0_enabled=None))
        self.assertFalse(conf["slack"][0]["enabled"])


class NotifierSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.sent = []
        self.cfg = {"notify": {"repeat_hours": 24, "slack": [{"name": "cfg", "webhook_env": "X"}]}}
        self.n = Notifier(self.cfg, self.tmp.name, sender=lambda u, p: self.sent.append(p))

    def tearDown(self):
        self.tmp.cleanup()

    def test_site_settings_override_config_and_persist(self):
        self.assertEqual((self.n.source, [r.name for r in self.n.routes]), ("config", ["cfg"]))
        conf, _ = config.from_form(form())
        self.n.reconfigure(conf, "tester")
        self.assertEqual((self.n.source, [r.name for r in self.n.routes], self.n.routes[0].repeat_hours), ("site", ["dba"], 12))
        again = Notifier(self.cfg, self.tmp.name)                              # 재시작해도 사이트 설정 유지
        self.assertEqual(again.source, "site")
        self.assertEqual(config.meta(self.tmp.name)["updated_by"], "tester")
        self.n.revert_to_config()
        self.assertEqual((self.n.source, [r.name for r in self.n.routes]), ("config", ["cfg"]))

    def test_paused_route_does_not_send(self):
        conf, _ = config.from_form(form(r0_enabled=None))
        self.n.reconfigure(conf)
        self.assertFalse(self.n.enabled)
        self.assertEqual(self.n.run(snap([])), [])
        self.assertEqual([r.name for r in self.n.all_routes], ["dba"])

    def test_preview_does_not_send_or_record(self):
        task = {"kind": "task", "account": "prod-1", "region": "r", "id": "t", "status": "failed", "tables_errored": 0}
        conf, _ = config.from_form(form())
        self.n.reconfigure(conf)
        p = self.n.preview(snap([], dms=[task]))[0]
        self.assertTrue(p["baseline"])                                         # 아직 시작 전
        self.n.run(snap([]))                                                   # 기준점 (문제 없음)
        p = self.n.preview(snap([], dms=[task]))[0]
        self.assertEqual([a["key"] for a in p["send"]], ["dms|prod-1|r|t"])
        self.assertEqual(len(self.sent), 1)                                    # 시작 안내 1건뿐 (미리보기는 안 보냄)
        self.assertEqual(self.n.preview(snap([], dms=[task]))[0]["send"][0]["key"], "dms|prod-1|r|t")

    def test_reset_makes_baseline_again(self):
        conf, _ = config.from_form(form())
        self.n.reconfigure(conf)
        self.n.run(snap([]))
        self.assertTrue(self.n.route("dba").store.initialized)
        self.assertTrue(self.n.reset("dba"))
        self.assertFalse(self.n.route("dba").store.initialized)
        self.assertFalse(self.n.reset("nope"))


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

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def csrf(self):
        body = self.client.get("/settings/notify").get_data(as_text=True)
        return re.search(r'name="csrf" value="([0-9a-f]+)"', body).group(1)

    def test_page_and_menu(self):
        r = self.client.get("/settings/notify")
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn("반복 방지 규칙", body)
        self.assertIn("데모 모드에서는 Slack 으로 보내지 않고", body)
        self.assertNotIn('class="filterbar"', body)
        self.assertIn("알림 설정", self.client.get("/").get_data(as_text=True))

    def test_post_requires_csrf(self):
        self.assertEqual(self.client.post("/settings/notify", data=dict(form())).status_code, 400)

    def test_save_test_reset_revert(self):
        data = dict(form(), csrf=self.csrf())
        r = self.client.post("/settings/notify", data=data)
        self.assertEqual(r.status_code, 302)
        saved = json.load(open(os.path.join("data", "demo", "notify-settings.json"), encoding="utf-8"))
        self.assertEqual(saved["notify"]["slack"][0]["name"], "dba")
        self.assertFalse(os.path.exists(os.path.join("data", "notify-settings.json")))   # 데모는 실제 설정과 분리
        body = self.client.get("/settings/notify").get_data(as_text=True)
        self.assertIn('value="dba"', body)
        self.assertIn("✗ 없음", body)                                         # 환경변수 SLACK_DBA 없음 (값은 표시 안 함)
        r = self.client.post("/settings/notify/test", data={"csrf": self.csrf(), "route": "dba"}, follow_redirects=True)
        self.assertIn("테스트 실패", r.get_data(as_text=True))
        r = self.client.post("/settings/notify/reset", data={"csrf": self.csrf(), "route": "dba"}, follow_redirects=True)
        self.assertIn("반복 방지 기록을 지웠습니다", r.get_data(as_text=True))
        r = self.client.post("/settings/notify/revert", data={"csrf": self.csrf()}, follow_redirects=True)
        self.assertIn("config.yaml 의 notify: 설정으로 돌아갔습니다", r.get_data(as_text=True))

    def test_invalid_input_shows_errors_and_keeps_old(self):
        from dbaradar.web import core
        before = dict(core.NOTIFIER.conf)
        r = self.client.post("/settings/notify", data=dict(form(r0_webhook_env="https://hooks.slack.com/x"), csrf=self.csrf()))
        self.assertEqual(r.status_code, 400)
        body = r.get_data(as_text=True)
        self.assertIn("웹훅 주소를 직접 넣지", body)
        self.assertNotIn("hooks.slack.com/x", body)                            # 잘못 넣은 주소를 화면에 되돌려 보여주지 않음
        self.assertNotIn('class="filterbar"', body)                            # 설정 화면에는 계정 · 리전 필터 없음
        self.assertEqual(core.NOTIFIER.conf, before)

    def test_read_only_when_web_edit_false(self):
        settings = self.A.svc().settings
        with mock.patch.dict(settings, {"notify": {"web_edit": False}}):
            body = self.client.get("/settings/notify").get_data(as_text=True)
            self.assertIn("보기만 할 수 있습니다", body)
            self.assertEqual(self.client.post("/settings/notify", data=dict(form(), csrf=self.csrf())).status_code, 403)


if __name__ == "__main__":
    unittest.main()
