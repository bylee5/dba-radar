"""자체 점검(권장사항) 규칙."""
import unittest
from datetime import datetime, timedelta, timezone

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.checks import run_checks


def checks_of(rows, settings=None):
    return {(c["db_label"], c["check"]): c["severity"] for c in run_checks(snap(rows), settings or {})}


class ChecksTest(unittest.TestCase):
    def test_clean_rds_only_log_hint(self):
        got = checks_of([db(log_exports=["error"])])
        self.assertEqual(got, {})

    def test_public_and_unencrypted(self):
        got = checks_of([db(public=True, encrypted=False)])
        self.assertEqual(got[("db1", "퍼블릭 액세스")], "high")
        self.assertEqual(got[("db1", "스토리지 미암호화")], "high")

    def test_short_backup(self):
        got = checks_of([db(backup_retention=1, log_exports=["error"])], {"checks": {"min_backup_retention_days": 7}})
        self.assertEqual(got[("db1", "백업 보관 기간 짧음")], "medium")

    def test_missing_cloudwatch_logs_only_for_aws(self):
        got = checks_of([db(ident="aws-db"), db(kind="VM", ident="vm-db", account="vc", region="on-prem"),
                         db(kind="AliRDS", ident="ali-db", account="ali", region="cn-shanghai", cloud="ali")])
        self.assertIn(("aws-db", "CloudWatch 로그 미수집"), got)
        self.assertNotIn(("vm-db", "CloudWatch 로그 미수집"), got)
        self.assertNotIn(("ali-db", "CloudWatch 로그 미수집"), got)

    def test_alibaba_whitelist_open_to_world(self):
        got = checks_of([db(kind="AliRDS", ident="ali-db", cloud="ali", whitelist=["10.0.0.0/8", "0.0.0.0/0"])])
        self.assertEqual(got[("ali-db", "IP 화이트리스트 전체 허용")], "high")

    def test_alibaba_prepaid_expiry(self):
        soon = datetime.now(timezone.utc) + timedelta(days=3)
        got = checks_of([db(kind="AliRDS", ident="ali-db", cloud="ali", expire_time=soon, pay_type="Prepaid")])
        self.assertEqual(got[("ali-db", "구독(선불) 만료 임박")], "high")

    def test_required_tags(self):
        got = checks_of([db(tags={"Owner": "x"}, log_exports=["error"])], {"tags": {"required": ["Owner", "Service"]}})
        self.assertIn(("db1", "필수 태그 누락"), got)

    def test_self_hosted_not_checked_for_deletion_protection(self):
        got = checks_of([db(kind="EC2", ident="ec2-db", deletion_protection=False, log_exports=["x"])])
        self.assertNotIn(("ec2-db", "삭제 방지 꺼짐"), got)


if __name__ == "__main__":
    unittest.main()
