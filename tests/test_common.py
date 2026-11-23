"""클라우드 공통 도구: 서버 설치형 DB 판단 규칙(EC2 · ECS), 엔진 추정, 제외 엔진(Redis 등)."""
import unittest

from tests import ROOT  # noqa: F401
from dbaradar.common import guess_engine, is_excluded_engine, server_db_match

CONF = {
    "name_patterns": ["*db*"],
    "tags": {"Application": ["*mysql*", "*mongo*"], "Team": ["dbt"]},
    "exclude_name_patterns": ["*-dbgw-*"],
}


class Ec2DbMatchTest(unittest.TestCase):
    def test_name_pattern(self):
        self.assertEqual(server_db_match({"Name": "prod-db-01"}, CONF), "Name=prod-db-01")

    def test_tag_team_dbt(self):
        self.assertEqual(server_db_match({"Name": "admin-01", "Team": "dbt"}, CONF), "Team=dbt")

    def test_tag_is_case_insensitive_and_trimmed(self):
        self.assertEqual(server_db_match({"Name": "admin-01", "team": " DBT "}, CONF), "team= DBT ")

    def test_other_team_is_not_db(self):
        self.assertIsNone(server_db_match({"Name": "admin-01", "Team": "dev"}, CONF))

    def test_application_tag(self):
        self.assertEqual(server_db_match({"Name": "x", "Application": "MySQL 8"}, CONF), "Application=MySQL 8")

    def test_exclude_wins(self):
        self.assertIsNone(server_db_match({"Name": "cn-dbgw-01", "Team": "dbt"}, {**CONF, "exclude_name_patterns": ["cn-dbgw-*"]}))


class EngineTest(unittest.TestCase):
    def test_guess_engine(self):
        self.assertEqual(guess_engine("prod-mysql-01"), "mysql")
        self.assertEqual(guess_engine("erp-mssql"), "sqlserver")
        self.assertEqual(guess_engine("PG-pgsql"), "postgresql")
        self.assertEqual(guess_engine("my-mariadb"), "mariadb")
        self.assertEqual(guess_engine("web-01"), "unknown")

    def test_redis_family_excluded(self):
        for e in ("redis", "Redis 6.0", "valkey", "tair", "memcached"):
            self.assertTrue(is_excluded_engine(e), e)
        for e in ("mysql", "sqlserver", "mongodb", "", None):
            self.assertFalse(is_excluded_engine(e), e)


if __name__ == "__main__":
    unittest.main()
