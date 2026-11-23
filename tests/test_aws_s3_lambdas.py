"""AWS S3 · Lambda 수집 (dbaradar.aws.s3 · dbaradar.aws.lambdas) — 데모용 가짜 boto3 클라이언트로 실행."""
import unittest

from botocore.exceptions import ClientError

from tests import ROOT  # noqa: F401
from dbaradar.aws import guard, lambdas, s3
from dbaradar.demo import FakeAccount

ACCT = {"name": "prod", "account_id": "111111111111", "regions": ["ap-northeast-2"]}


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "Op")


class S3CallTest(unittest.TestCase):
    def test_states(self):
        self.assertEqual(s3._s3call(lambda: 1), (1, "ok"))

        def missing():
            raise client_error("NoSuchBucketPolicy")

        def denied():
            raise client_error("AccessDenied")

        def other():
            raise client_error("InternalError")
        self.assertEqual(s3._s3call(missing, {"x": 1}), ({"x": 1}, "none"))
        self.assertEqual(s3._s3call(denied), (None, "denied"))
        self.assertEqual(s3._s3call(other), (None, "error"))


class CollectS3Test(unittest.TestCase):
    def setUp(self):
        guard.clear_denied()

    def test_buckets_have_public_verdict_and_sizes(self):
        rows = s3.collect_s3(FakeAccount(ACCT, ["ap-northeast-2"]), "ap-northeast-2", {})
        self.assertTrue(rows)
        for r in rows:
            self.assertIn(r["public"], ("public", "blocked", "open", "unknown"), r["name"])
            self.assertTrue(r["arn"].startswith("arn:aws:s3:::"))
        self.assertTrue(any(r["size_bytes"] for r in rows))


class LambdaTest(unittest.TestCase):
    def setUp(self):
        guard.clear_denied()
        lambdas.clear_metric_cache()

    def test_env_hosts_keeps_only_hosts(self):
        env = {"DB_URL": "mysql://user:pw@prod-db.abc.ap-northeast-2.rds.amazonaws.com:3306/app",
               "REDIS": "10.0.1.5:6379", "NAME": "app", "SECRET": "s3cr3t", "SHORT": "a.b"}
        self.assertEqual(lambdas.env_hosts(env), ["10.0.1.5", "prod-db.abc.ap-northeast-2.rds.amazonaws.com"])

    def test_runtime_status(self):
        self.assertEqual(lambdas.runtime_status("python3.8", {}), "deprecated")
        self.assertEqual(lambdas.runtime_status("python3.10", {}), "ending")
        self.assertEqual(lambdas.runtime_status("python3.12", {}), "ok")
        self.assertEqual(lambdas.runtime_status(None, {}), "image")
        self.assertEqual(lambdas.runtime_status("python3.12", {"lambda": {"deprecated_runtimes": ["python3.12"]}}), "deprecated")

    def test_collect_does_not_keep_env_values(self):
        rows = lambdas.collect_lambda(FakeAccount(ACCT, ["ap-northeast-2"]), "ap-northeast-2", {})
        self.assertTrue(rows)
        for r in rows:
            self.assertNotIn("env", r)                     # 환경변수 값은 저장하지 않음 (키 이름 · 호스트만)
            self.assertIsInstance(r["env_keys"], list)
            self.assertIn(r["runtime_status"], ("ok", "ending", "deprecated", "image"))

    def test_metrics_period_setting(self):
        self.assertEqual(lambdas.lambda_metrics_period({}), 6 * 3600)
        self.assertEqual(lambdas.lambda_metrics_period({"lambda": {"metrics_refresh_seconds": 60}}), 60)


class GuardTest(unittest.TestCase):
    def setUp(self):
        guard.clear_denied()

    def test_denied_is_remembered_per_account(self):
        class A:
            name = "acct"
        calls = []

        def fn():
            calls.append(1)
            raise client_error("AccessDenied")
        with self.assertRaises(ClientError):
            guard.guarded(A(), "s3:ListAllMyBuckets", fn)
        with self.assertRaises(guard.CachedDenied):
            guard.guarded(A(), "s3:ListAllMyBuckets", fn)   # 다시 호출하지 않음
        self.assertEqual(len(calls), 1)

    def test_other_errors_not_remembered(self):
        class A:
            name = "acct"
        for _ in range(2):
            with self.assertRaises(ClientError):
                guard.guarded(A(), "x", lambda: (_ for _ in ()).throw(client_error("Throttling")))


if __name__ == "__main__":
    unittest.main()
