"""패키지 구조: 수집기 묶음 · 데이터셋 · 화면 라우트가 빠짐없이 연결돼 있는지."""
import importlib
import pkgutil
import unittest

from tests import ROOT  # noqa: F401
import dbaradar
from dbaradar import alicloud, aws
from dbaradar.service import Service

ROUTES = {"/", "/maintenance", "/recommendations", "/tags", "/api/metrics", "/metrics", "/api/server-status", "/changes", "/inventory", "/db",
          "/domains", "/s3", "/lambda", "/elb", "/events", "/network", "/network/run", "/network/targets.json",
          "/network/upload", "/network/clear", "/network/agent/<name>", "/api/netcheck/targets",
          "/api/netcheck/results", "/versions", "/logs", "/logs/view", "/replication", "/dms", "/dts", "/dms/task",
          "/dms/instance", "/api/dms-metrics", "/api/dms-log-errors", "/refresh", "/settings/notify",
          "/settings/notify/test", "/settings/notify/reset", "/settings/notify/revert", "/settings/notify/mute",
          "/settings/notify/unmute", "/settings/notify/mute-route", "/settings/notify/check-metrics",
          "/settings/notify/mute-server", "/settings/notify/unmute-server", "/settings/notify/alert",
          "/settings/notify/alert/delete", "/settings/notify/alert/toggle", "/settings/notify/destinations", "/api/db-log-errors",
          "/logs/ali", "/people", "/people/view", "/people/sync", "/audit", "/audit.csv"}


class StructureTest(unittest.TestCase):
    def test_every_module_imports(self):
        for m in pkgutil.walk_packages(dbaradar.__path__, "dbaradar."):
            with self.subTest(module=m.name):
                importlib.import_module(m.name)

    def test_old_modules_are_gone(self):
        for name in ("dbaradar.collectors", "dbaradar.s3lambda", "dbaradar.metrics"):
            with self.assertRaises(ImportError, msg=name):
                importlib.import_module(name)

    def test_service_datasets_come_from_aws_package(self):
        s = Service({"accounts": []}, api=aws)
        for ds, fn in s._fns.items():
            with self.subTest(dataset=ds):
                self.assertTrue(callable(fn))
                self.assertTrue(fn.__module__.startswith("dbaradar.aws."), fn.__module__)
        for name in ("clear_denied", "clear_metric_cache", "list_log_streams", "fetch_log_events", "dms_events",
                     "dms_task_detail"):
            self.assertTrue(callable(getattr(aws, name)), name)

    def test_alicloud_collectors_match_datasets(self):
        self.assertEqual(set(alicloud.COLLECTORS), set(alicloud.DATASETS))
        self.assertTrue(set(alicloud.DB_DATASETS) <= set(alicloud.DATASETS))

    def test_routes(self):
        import app
        rules = {r.rule for r in app.app.url_map.iter_rules() if r.endpoint != "static"}
        self.assertEqual(rules, ROUTES)

    def test_example_config_is_valid_yaml(self):
        import os
        import yaml
        with open(os.path.join(ROOT, "config.example.yaml"), encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        self.assertIn("Role", cfg["ec2_db"]["tags"])

    def test_templates_found_from_package_app(self):
        import app
        self.assertTrue(app.app.jinja_loader.get_source(app.app.jinja_env, "base.html"))


if __name__ == "__main__":
    unittest.main()
