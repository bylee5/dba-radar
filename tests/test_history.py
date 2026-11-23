"""변경 이력: 신규 · 변경 · 삭제 기록, 조회 실패한 범위는 삭제로 보지 않음. 임시 DB 파일만 사용."""
import os
import tempfile
import unittest

from tests import ROOT  # noqa: F401
from tests.helpers import db, snap
from dbaradar.history import History

SCOPE = ["rds", "aws-main", "ap-northeast-2"]


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # Windows: SQLite 파일 잠금
        self.h = History(os.path.join(self.tmp.name, "h.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def kinds(self):
        return sorted((c["change"], c["name"], c["field"] or "") for c in self.h.changes(days=None))

    def test_baseline_then_changes(self):
        a, b = db(ident="a"), db(ident="b")
        self.h.record(snap([a, b], scopes=[SCOPE]))
        self.assertEqual(self.kinds(), [])                       # 첫 기록은 기준점 (변경 아님)
        self.assertIsNotNone(self.h.baseline_at())

        a2 = {**a, "engine_version": "8.0.36"}
        c = db(ident="c")
        self.h.record(snap([a2, c], scopes=[SCOPE]))              # a 변경, b 삭제, c 신규
        self.assertEqual(self.kinds(), [("created", "c", ""), ("deleted", "b", ""), ("modified", "a", "engine_version")])

    def test_failed_scope_is_not_deletion(self):
        a, b = db(ident="a"), db(ident="b")
        self.h.record(snap([a, b], scopes=[SCOPE]))
        err = [{"dataset": "rds", "account": "aws-main", "region": "ap-northeast-2", "error": "timeout"}]
        self.h.record(snap([a], scopes=[SCOPE], errors=err))
        self.assertEqual(self.kinds(), [])

    def test_transient_status_ignored(self):
        a = db(ident="a")
        self.h.record(snap([a], scopes=[SCOPE]))
        self.h.record(snap([{**a, "status": "backing-up"}], scopes=[SCOPE]))
        self.assertEqual(self.kinds(), [])

    def test_same_snapshot_twice_records_nothing(self):
        a = db(ident="a")
        s = snap([a], scopes=[SCOPE])
        self.h.record(s)
        self.assertEqual(self.h.record(s), 0)


if __name__ == "__main__":
    unittest.main()
