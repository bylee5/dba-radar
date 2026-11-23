"""용어 통일 · 상태값 통일 · 클라우드 구분."""
import unittest

from tests import ROOT  # noqa: F401  (sys.path 설정)
from dbaradar import terms


class StatusTextTest(unittest.TestCase):
    def test_running_states_unified(self):
        for raw in ("available", "Running", "poweredOn", "POWERED_ON", "Normal", "Synchronizing"):
            self.assertEqual(terms.status_text(raw), "실행 중", raw)

    def test_stopped_and_error(self):
        self.assertEqual(terms.status_text("stopped"), "중지")
        self.assertEqual(terms.status_text("POWERED_OFF"), "중지")
        self.assertEqual(terms.status_text("failed"), "오류")
        self.assertEqual(terms.status_text("MigrationFailed"), "오류")
        self.assertEqual(terms.status_text("storage-full"), "스토리지 가득 참")

    def test_value_with_space(self):
        self.assertEqual(terms.status_text("load complete"), "로드 완료")

    def test_unknown_is_kept(self):
        self.assertEqual(terms.status_text("weird-state"), "weird-state")
        self.assertEqual(terms.status_text(None), "")


class TermTest(unittest.TestCase):
    def test_title_lists_each_cloud(self):
        title = terms.term_title("acl")
        self.assertIn("AWS: 보안그룹", title)
        self.assertIn("알리바바: IP 화이트리스트", title)
        self.assertEqual(terms.term_text("acl"), "접근 허용 규칙")

    def test_load_balancer(self):
        self.assertEqual(terms.term_text("lb"), "로드밸런서")
        self.assertIn("AWS: ELB", terms.term_title("lb"))

    def test_every_term_has_text_and_cloud_names(self):
        for key, (text, per_cloud) in terms.TERMS.items():
            self.assertTrue(text, key)
            self.assertTrue(per_cloud, key)
            self.assertTrue(set(per_cloud) <= set(terms.CLOUD_NAME), key)

    def test_unknown_key(self):
        self.assertEqual(terms.term_title("nope"), "")
        self.assertEqual(terms.term_text("nope"), "nope")


class CloudOfTest(unittest.TestCase):
    def test_cloud_of(self):
        self.assertEqual(terms.cloud_of({"cloud": "ali", "kind": "AliRDS"}), "ali")
        self.assertEqual(terms.cloud_of({"kind": "VM", "region": "on-prem"}), "vm")
        self.assertEqual(terms.cloud_of({"kind": "RDS", "region": "ap-northeast-2"}), "aws")
        self.assertEqual(terms.cloud_of({"kind": "task", "region": "ap-northeast-2"}), "aws")  # DMS 등 AWS 데이터셋


if __name__ == "__main__":
    unittest.main()
