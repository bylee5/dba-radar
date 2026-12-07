"""임직원: Slack 사용자 조회 · 입사 · 퇴사 비교 · 화면 (실제 Slack 에는 접속하지 않음)."""
import os
import re
import tempfile
import time
import json
import unittest
import urllib.error
from datetime import date, timedelta, timezone
from unittest import mock

from tests import ROOT  # noqa: F401
from dbaradar.people import Directory, HrApiError, HrClient, SlackApiError, SlackClient
from dbaradar.people.hr import normalize_hr
from dbaradar.people.reading import korean_reading, reading, rule_reading
from dbaradar.people.slack import custom_fields, normalize, photo_of, split_names, split_title, status_of
from dbaradar.people.tenure import months_between, months_text, parse_date, tenure

LABELS = {"F1": "LDAP", "F2": "자리"}


def member(sid, real="", disp="", email="", deleted=False, status=("", ""), exp=0, guest=False, bot=False, **prof):
    return {"id": sid, "team_id": "T1", "deleted": deleted, "is_restricted": guest, "is_bot": bot,
            "profile": {"real_name": real, "display_name": disp, "email": email, "status_text": status[0],
                        "status_emoji": status[1], "status_expiration": exp, **prof}}


class FakeClient:
    """Slack 가짜 응답. members 를 바꿔 가며 입사 · 퇴사를 흉내낸다."""

    def __init__(self):
        self.members = []
        self.fields = {}         # sid → {"F1": {"value": ...}}
        self.labels = dict(LABELS)
        self.label_error = None
        self.profile_calls = []
        self.presence_calls = []
        self.fail_live = False

    def users(self):
        return list(self.members)

    def field_labels(self):
        if self.label_error:
            raise SlackApiError(self.label_error, "users.profile:read")
        return self.labels

    def profile(self, sid):
        self.profile_calls.append(sid)
        if self.fail_live:
            raise SlackApiError("ratelimited")
        m = next(m for m in self.members if m["id"] == sid)
        return {**m["profile"], "fields": self.fields.get(sid, {})}

    def presence(self, sid):
        self.presence_calls.append(sid)
        return "active"


class SlackClientTest(unittest.TestCase):
    def test_pagination_and_auth_header(self):
        pages = [{"ok": True, "members": [{"id": "U1"}], "response_metadata": {"next_cursor": "c2"}},
                 {"ok": True, "members": [{"id": "U2"}], "response_metadata": {"next_cursor": ""}}]
        urls = []

        def http(url, token):
            urls.append((url, token))
            return 200, {}, pages[len(urls) - 1]
        users = SlackClient("xoxb-test", http=http).users()
        self.assertEqual([u["id"] for u in users], ["U1", "U2"])
        self.assertIn("cursor=c2", urls[1][0])
        self.assertTrue(all(t == "xoxb-test" for _, t in urls))

    def test_rate_limit_retry(self):
        calls, slept = [], []

        def http(url, token):
            calls.append(url)
            return (429, {"Retry-After": "3"}, {}) if len(calls) == 1 else (200, {}, {"ok": True, "presence": "away"})
        self.assertEqual(SlackClient("t", http=http, sleep=slept.append).presence("U1"), "away")
        self.assertEqual(slept, [3.0])

    def test_errors_explain_scope_and_hide_token(self):
        c = SlackClient("xoxb-secret", http=lambda u, t: (200, {}, {"ok": False, "error": "missing_scope", "needed": "users:read.email"}))
        with self.assertRaises(SlackApiError) as cm:
            c.users()
        self.assertIn("권한", str(cm.exception))
        self.assertIn("users:read.email", str(cm.exception))
        self.assertNotIn("xoxb-secret", str(cm.exception))
        with self.assertRaises(SlackApiError) as cm:
            SlackClient("", http=lambda u, t: self.fail("호출하면 안 됨")).users()
        self.assertEqual(cm.exception.code, "not_authed")


class NormalizeTest(unittest.TestCase):
    def test_korean_and_english_names(self):
        self.assertEqual(split_names("김하늘", "Haneul Kim"), ("김하늘", "Haneul Kim"))
        self.assertEqual(split_names("Haneul Kim", "하늘"), ("하늘", "Haneul Kim"))
        self.assertEqual(split_names("", None, "Alex"), ("", "Alex"))
        p = normalize(member("U1", "김하늘", "Haneul Kim", "Haneul.Kim@Example.com", phone="010", title="DBA"))
        self.assertEqual((p["name_ko"], p["name_en"], p["email"], p["phone"], p["team_id"]),
                         ("김하늘", "Haneul Kim", "haneul.kim@example.com", "010", "T1"))
        self.assertTrue(normalize({"id": "USLACKBOT", "profile": {}})["bot"])

    def test_paired_display_name(self):
        # Slack 표시 이름 "Ben(이범용)" → 한글 이름 · 영어 이름으로 나눔
        self.assertEqual(split_names("Chris(정우진)"), ("정우진", "Chris"))
        self.assertEqual(split_names("정우진 (Chris)"), ("정우진", "Chris"))
        self.assertEqual(split_names("Chris（정우진）"), ("정우진", "Chris"))
        self.assertEqual(split_names("정우진", "Chris(정우진)"), ("정우진", "Chris"))  # 나눈 값 우선
        self.assertEqual(split_names("김하늘(DBA팀)"), ("김하늘(DBA팀)", ""))      # 둘 다 한글이면 그대로
        self.assertEqual(split_names("Alex (contractor)"), ("", "Alex (contractor)"))
        p = normalize(member("U6", "Chris(정우진)", "Chris(정우진)", "c@example.com"))
        self.assertEqual((p["name_ko"], p["name_en"], p["display_name"]), ("정우진", "Chris", "Chris(정우진)"))

    def test_split_title(self):
        self.assertEqual(split_title("DB운영팀/팀원"), ("DB운영팀", "팀원"))
        self.assertEqual(split_title(" 플랫폼실 / DB운영팀 / 팀장 "), ("플랫폼실 / DB운영팀", "팀장"))  # 마지막 / 기준
        self.assertEqual(split_title("DBA"), ("", "DBA"))
        self.assertEqual(split_title("DB운영팀/"), ("", "DB운영팀/"))
        self.assertEqual(split_title(None), ("", ""))

    def test_photo(self):
        self.assertEqual(photo_of({"image_48": "s", "image_192": "m", "image_512": "l"}), "l")
        self.assertEqual(photo_of({"image_48": "s"}), "s")
        self.assertEqual(photo_of({}), "")
        p = normalize(member("U1", "김하늘", image_48="s", image_72="t", image_512="l"))
        self.assertEqual((p["avatar"], p["photo"]), ("t", "l"))

    def test_english_name_reading(self):
        m = member("U6", "Chris(정우진)", "", "c@example.com")
        self.assertEqual(normalize(m)["name_en_ko"], "")
        m["profile"]["name_pronunciation"] = " 크리스 "
        self.assertEqual(normalize(m)["name_en_ko"], "크리스")
        del m["profile"]["name_pronunciation"]
        m["profile"]["pronouns"] = "크리스"                  # 대명사 칸에 적은 경우
        self.assertEqual(normalize(m)["name_en_ko"], "크리스")
        m["profile"]["pronouns"] = "그/그의"                 # 진짜 대명사는 무시
        self.assertEqual(normalize(m)["name_en_ko"], "")
        m["profile"]["pronouns"] = "he/him"
        self.assertEqual(normalize(m)["name_en_ko"], "")

    def test_custom_fields_by_label(self):
        prof = {"fields": {"F1": {"value": "hkim"}, "F2": {"value": " 7층 "}}}
        self.assertEqual(custom_fields(prof, LABELS, {"ldap": "ldap", "seat": "자리", "phone": "내선"}),
                         {"ldap": "hkim", "seat": "7층"})

    def test_expired_status_ignored(self):
        self.assertEqual(status_of({"status_text": "연차", "status_expiration": 100}, now=200)["text"], "")
        self.assertEqual(status_of({"status_text": "연차", "status_expiration": 300}, now=200)["text"], "연차")
        self.assertEqual(status_of({"status_text": "연차", "status_expiration": 0}, now=200)["text"], "연차")


class TenureTest(unittest.TestCase):
    KST = timezone(timedelta(hours=9))

    def test_parse_date(self):
        for s in ("2019-03-04", "2019.3.4", "2019/03/04", "20190304", "2019년 3월 4일", " 2019. 03. 04 "):
            self.assertEqual(parse_date(s), date(2019, 3, 4), s)
        for s in ("", None, "2019-13-01", "2019-02-30", "작년 봄", "03/04/2019"):
            self.assertIsNone(parse_date(s), s)

    def test_months(self):
        self.assertEqual(months_between(date(2024, 1, 15), date(2024, 3, 14)), 1)   # 꽉 찬 달만
        self.assertEqual(months_between(date(2024, 1, 15), date(2024, 3, 15)), 2)
        self.assertEqual(months_between(date(2024, 3, 1), date(2024, 1, 1)), 0)     # 거꾸로면 0
        self.assertEqual([months_text(n) for n in (None, 0, 5, 12, 38)],
                         ["", "1개월 미만", "5개월", "1년", "3년 2개월"])

    def test_sources(self):
        today = date(2026, 12, 7)
        t = tenure({"hire_date": "2023-01-02"}, "2020-01-01", 1_700_000_000, None, False, today, self.KST)
        self.assertEqual((t["hire_date"], t["hire_src"], t["months"], t["months_text"]),
                         ("2023-01-02", "프로필", 47, "3년 11개월"))                        # 사용자 정의 필드 우선
        t = tenure({}, "2020-01-01", None, None, False, today, self.KST)
        self.assertEqual((t["hire_date"], t["hire_src"]), ("2020-01-01", "프로필"))          # start_date
        t = tenure({}, "", 1_767_225_600, None, False, today, self.KST)                     # 2026-01-01 KST 09:00
        self.assertEqual((t["hire_date"], t["hire_src"], t["months"]), ("2026-01-01", "Slack 처음 확인 (추정)", 11))
        t = tenure({}, "", None, None, False, today, self.KST)
        self.assertEqual((t["hire_date"], t["months"], t["months_text"]), ("", None, ""))
        # 퇴사: 필드 → 비활성 확인일. 퇴사일을 모르면 개월 수도 비움
        t = tenure({"hire_date": "2019-09-02", "leave_date": "2026-10-31"}, "", None, None, True, today, self.KST)
        self.assertEqual((t["leave_date"], t["leave_src"], t["months"]), ("2026-10-31", "프로필", 85))
        t = tenure({"hire_date": "2019-09-02"}, "", None, 1_788_000_000, True, today, self.KST)
        self.assertEqual((t["leave_src"], t["months"]), ("Slack 비활성 확인 (추정)", 83))      # 2026-08-30 비활성 확인
        t = tenure({"hire_date": "2019-09-02"}, "", None, None, True, today, self.KST)
        self.assertEqual((t["leave_date"], t["months"]), ("", None))
        t = tenure({"hire_date": "2026-01-01", "leave_date": "2027-03-31"}, "", None, None, False, today, self.KST)
        self.assertEqual(t["months"], 11)                                                  # 퇴사 예정일이 미래면 오늘까지


def hr_row(idx, uid, name, en, email, dept="DB운영팀", pos="팀원", grade="팀원", sync="Google", corp=None, phone="010-1"):
    return {"UserIdx": idx, "UserId": uid, "UserName": name, "EnName": en, "Email": email, "CorpEmail": corp,
            "CellPhone": phone, "DeptName": dept, "PositionName": pos, "GradeName": grade, "CrewSyncType": sync,
            "IsUse": 1, "DeptIdx": 1, "GradeIdx": 1, "PositionIdx": 1, "DeptDuplList": None}


def hr_body(rows, code="0000"):
    return json.dumps({"code": code, "message": None if code == "0000" else "권한 없음", "error": None,
                       "data": rows if code == "0000" else None}).encode()


class HrClientTest(unittest.TestCase):
    ACT, EXT = "https://hr.example/active", "https://hr.example/external"

    def client(self, responses, token="tok-secret"):
        calls = []

        def http(url, tok):
            calls.append((url, tok))
            r = responses[url]
            if isinstance(r, Exception):
                raise r
            return r
        return HrClient(token, self.ACT, self.EXT, http=http), calls

    def test_users_normalized(self):
        rows = [hr_row(1, "ben.lee", "이범용", "Ben", "Ben.Lee@Example.com", corp="b@kakaocorp.com"),
                hr_row(2, "ex_a.b", "외부_홍길동", "gildong", "a@gmail.com", dept="협력사", pos="미지정", grade="미지정",
                       sync="Out"),
                hr_row(3, "x.y", "김철수", "Chulsoo", "x.y@example.com")]
        c, calls = self.client({self.ACT: hr_body(rows), self.EXT: hr_body([hr_row(3, "x.y", "", "", "")])},
                               token="Bearer tok-secret")
        users = c.users()
        self.assertEqual(calls, [(self.ACT, "tok-secret"), (self.EXT, "tok-secret")])   # "Bearer " 는 떼고 보냄
        self.assertEqual(users[0], {"hr_id": "1", "ldap": "ben.lee", "name_ko": "이범용", "name_en": "Ben",
                                    "email": "ben.lee@example.com", "corp_email": "b@kakaocorp.com", "phone": "010-1",
                                    "dept": "DB운영팀", "role": "팀원", "grade": "팀원", "external": False})
        self.assertEqual((users[1]["role"], users[1]["grade"], users[1]["external"]), ("", "", True))  # 미지정 → 비움
        self.assertTrue(users[2]["external"])                                          # 외부 인력 목록에 있음

    def test_errors(self):
        with self.assertRaises(HrApiError) as cm:
            HrClient("", self.ACT, http=lambda u, t: self.fail("호출하면 안 됨")).users()
        self.assertIn("토큰이 없습니다", str(cm.exception))
        cases = [(urllib.error.HTTPError(self.ACT, 401, "Unauthorized", {}, None), "만료"),
                 (urllib.error.URLError("timed out"), "접속하지 못했습니다"),
                 (b"<html>", "JSON 이 아닙니다"),
                 (hr_body([], code="9001"), "권한 없음")]
        for resp, msg in cases:
            with self.subTest(msg=msg):
                c, _ = self.client({self.ACT: resp, self.EXT: hr_body([])})
                with self.assertRaises(HrApiError) as cm:
                    c.users()
                self.assertIn(msg, str(cm.exception))
                self.assertNotIn("tok-secret", str(cm.exception))


class FakeHr:
    def __init__(self):
        self.rows = []
        self.error = None
        self.calls = 0

    def users(self):
        self.calls += 1
        if self.error:
            raise HrApiError(self.error)
        return [normalize_hr(r) for r in self.rows]


class HrDirectoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.now = [1_800_000_000.0]
        self.slack = FakeClient()
        self.slack.members = [member("U1", "Ben(이범용)", "Ben(이범용)", "ben.lee@example.com", title="DBA"),
                              member("U2", "박서연", "", "seo@kakaocorp.com"),
                              member("U3", "Alex", "", "alex@partner.example", guest=True),
                              member("U9", "퇴사자", "", "old@example.com", deleted=True)]
        self.hr = FakeHr()
        self.hr.rows = [hr_row(1, "ben.lee", "이범용", "Ben", "ben.lee@example.com", pos="팀원", grade="팀원"),
                        hr_row(2, "seoyeon.park", "박서연", "Seoyeon", "seoyeon.park@example.com", dept="플랫폼팀",
                               corp="seo@kakaocorp.com"),
                        hr_row(7, "jimin.han", "한지민", "Jimin", "jimin.han@example.com", dept="인프라운영팀")]
        self.hr.rows += [hr_row(100 + i, f"u{i}", f"직원{i}", "", f"u{i}@example.com") for i in range(10)]

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, slack=True):
        conf = {"slack": {"fields": {}}, "hr": {"active_url": "https://hr.example/active"}}
        return Directory({"people": conf}, self.tmp.name,
                         client_factory=(lambda tok: self.slack) if slack else None,
                         hr_client_factory=lambda tok: self.hr, clock=lambda: self.now[0], sleep=lambda s: None)

    def test_merge_by_email_hr_first(self):
        d = self.make()
        r = d.sync()
        self.assertEqual((r["hr"]["total"], r["slack"]["total"]), (13, 3))
        ben = d.get("U1", live=False)[0]
        self.assertEqual((ben["name_ko"], ben["name_en"], ben["ldap"], ben["dept"], ben["role"], ben["grade"]),
                         ("이범용", "Ben", "ben.lee", "DB운영팀", "팀원", "팀원"))            # Slack 직함 "DBA" 대신 HR
        self.assertEqual((ben["key"], ben["hr_id"], ben["src_hr"], ben["src_slack"]), ("U1", "1", True, True))
        seo = d.get("U2", live=False)[0]                                                # 공동체 메일(CorpEmail)로 묶임
        self.assertEqual((seo["hr_id"], seo["dept"], seo["corp_email"]), ("2", "플랫폼팀", "seo@kakaocorp.com"))
        jimin = d.get("hr:7", live=False)[0]                                            # HR 에만 있음
        self.assertEqual((jimin["name_ko"], jimin["src_slack"], jimin["dm_app"], jimin["key"]),
                         ("한지민", False, "", "hr:7"))
        alex = d.get("U3", live=False)[0]                                               # Slack 에만 있음
        self.assertEqual((alex["src_hr"], alex["guest"]), (False, True))
        self.assertEqual((ben["dept_role"], jimin["dept_role"], alex["dept_role"]), ("DB운영팀/팀원", "인프라운영팀/팀원", ""))
        self.assertEqual((ben["name_en_ko"], ben["name_en_ko_src"]), ("벤", "dict"))
        self.assertEqual((jimin["name_en_ko"], jimin["name_en_ko_label"]), ("지민", "한글 이름"))
        self.assertIn("벤", [r["name_en_ko"] for r in d.people(q="벤")])                 # 한글 읽기로 검색
        self.slack.members[2]["profile"]["title"] = "DBA"                               # / 없는 Slack 직함 → 직책만
        d.sync()
        self.assertEqual(d.get("U3", live=False)[0]["dept_role"], "DBA")
        c = d.counts()
        self.assertEqual((c[""], c["noslack"], c["nohr"], c["left"], c["all"]), (13, 11, 1, 0, 14))  # 재직은 HR 기준 (U3 Slack만 제외)
        self.assertNotIn("U3", [r["key"] for r in d.people()])                           # 재직 목록엔 HR 재직자만
        self.assertNotIn("U3", [r["key"] for r in d.people(filt="guest")])
        self.assertIn("U3", [r["key"] for r in d.people(filt="all")])                    # 전체 · Slack만 에서는 보임
        self.assertTrue(all(r["src_hr"] for r in d.people()))                            # U9: HR 에 없는 비활성 Slack 계정
        self.assertNotIn("U9", [r["key"] for r in d.people(filt="all")])                 # 목록에서 빠짐
        self.assertTrue(d.get("U9", live=False)[0]["deleted"])                           # 상세 보기는 그대로
        self.assertEqual([r["key"] for r in d.people(filt="noslack", q="한지민")], ["hr:7"])
        self.assertEqual([r["key"] for r in d.people(filt="nohr")], ["U3"])
        self.assertEqual([r["key"] for r in d.people(q="인프라운영팀")], ["hr:7"])
        self.assertIn(("noslack", "HR만"), d.filters)
        self.assertEqual(d.filters[-2:], [("guess", "읽기 추정"), ("all", "전체")])

    def test_sorted_by_department_then_role(self):
        self.hr.rows = [hr_row(1, "a", "가팀원", "", "a@example.com", dept="B팀", pos="팀원"),
                        hr_row(2, "b", "나팀장", "", "b@example.com", dept="B팀", pos="팀장"),
                        hr_row(3, "c", "다팀원", "", "c@example.com", dept="A팀", pos="팀원"),
                        hr_row(4, "d", "라외부", "", "d@example.com", dept="", pos="미지정"),
                        hr_row(5, "e", "마그룹장", "", "e@example.com", dept="B팀", pos="그룹장")]
        d = self.make(slack=False)
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": ""}):
            d.sync()
            self.assertEqual([r["name_ko"] for r in d.people()], ["다팀원", "마그룹장", "나팀장", "가팀원", "라외부"])

    def test_reading_guess_filter(self):
        self.hr.rows = [hr_row(1, "a", "김철수", "Kadin", "a@example.com"),          # 사전에 없음 → 추정
                        hr_row(2, "b", "이범용", "Ben", "b@example.com"),            # 사전
                        hr_row(3, "c", "한지민", "Jimin", "c@example.com"),          # 한글 이름
                        hr_row(4, "d", "박민수", "", "d@example.com")]               # 영어 이름 없음
        conf = {"hr": {"active_url": "https://hr.example/active"}, "en_reading": {}}
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": ""}):
            d = Directory({"people": conf}, self.tmp.name, hr_client_factory=lambda tok: self.hr, clock=lambda: self.now[0])
            d.sync()
            self.assertEqual([r["name_ko"] for r in d.people(filt="guess")], ["김철수"])
            self.assertEqual(d.counts()["guess"], 1)
            conf["en_reading"] = {"kadin": "케이든"}                                   # 직접 지정하면 추정에서 빠짐
            d = Directory({"people": conf}, self.tmp.name, hr_client_factory=lambda tok: self.hr, clock=lambda: self.now[0])
            self.assertEqual(d.people(filt="guess"), [])
            self.assertEqual(d.get("hr:1", live=False)[0]["name_en_ko"], "케이든")

    def test_hr_join_leave(self):
        d = self.make()
        d.sync()
        self.now[0] += 86400
        self.hr.rows.append(hr_row(8, "new.one", "신입", "New", "new.one@example.com"))
        self.hr.rows = [r for r in self.hr.rows if r["UserIdx"] != 1]                   # 이범용 퇴사
        r = d.sync()
        self.assertEqual((r["hr"]["joined"], r["hr"]["left"]), (1, 1))
        ben = d.get("U1", live=False)[0]                                                # Slack 은 아직 활성이어도 HR 기준 퇴사
        self.assertTrue(ben["deleted"])
        self.assertEqual([r["key"] for r in d.people(filt="left")], ["U1"])               # HR 퇴사자만 퇴사로 셈
        self.assertEqual(ben["leave_src"], "HR 재직 목록에서 빠짐 (추정)")
        self.assertEqual(ben["dm_app"], "slack://user?team=T1&id=U1")                   # Slack 계정은 살아 있으니 DM 가능
        new = d.get("hr:8", live=False)[0]
        self.assertEqual((new["new"], new["hire_src"]), (True, "HR 목록에 처음 나타남 (추정)"))
        self.assertEqual([(c["type"], c["src"], c["key"]) for c in d.changes()],
                         [("joined", "hr", "hr:8"), ("left", "hr", "hr:1")])
        self.now[0] += 86400
        self.hr.rows.append(hr_row(1, "ben.lee", "이범용", "Ben", "ben.lee@example.com"))
        self.assertEqual(d.sync()["hr"]["reactivated"], 1)
        self.assertFalse(d.get("U1", live=False)[0]["deleted"])

    def test_slack_deactivated_but_hr_active(self):
        d = self.make()
        d.sync()
        self.now[0] += 86400
        self.slack.members[0] = member("U1", "Ben(이범용)", "", "ben.lee@example.com", deleted=True)
        d.sync()
        ben = d.get("U1", live=False)[0]
        self.assertFalse(ben["deleted"])                                                # HR 재직이면 재직
        self.assertEqual(ben["dm_app"], "")                                             # 비활성 Slack 계정엔 DM 링크 없음
        self.assertEqual(d.changes(), [])                                               # HR 사람의 Slack 기록은 숨김

    def test_big_drop_is_not_recorded_as_leaving(self):
        d = self.make()
        d.sync()
        self.hr.rows = self.hr.rows[:3]                                                 # 13명 → 3명
        r = d.sync()                                                                    # Slack 은 성공했으니 오류를 올리지 않음
        self.assertIsNone(r["hr"])
        self.assertIn("비정상적으로 줄었습니다", d.hr_error)
        self.assertFalse(d.get("hr:105", live=False)[0]["deleted"])
        self.assertEqual(d.changes(), [])

    def test_failures(self):
        d = self.make()
        self.hr.error = "HR API 에 접속하지 못했습니다"
        r = d.sync()
        self.assertEqual((r["hr"], r["slack"]["total"], d.hr_error), (None, 4 - 1, "HR API 에 접속하지 못했습니다"))
        self.slack.members = None                                                       # Slack 도 실패
        self.slack.users = lambda: (_ for _ in ()).throw(SlackApiError("invalid_auth"))
        with self.assertRaises(SlackApiError):
            d.sync()
        self.hr.error = None
        d.sync()                                                                        # HR 만 성공해도 올리지 않음
        self.assertEqual(d.hr_error, "")

    def test_hr_only_without_slack_token(self):
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": "", "HR_API_TOKEN": ""}):
            d = self.make(slack=False)
            self.assertFalse(d.slack_on)                                                # HR 을 켜면 Slack 토큰 없을 땐 건너뜀
            self.assertTrue(d.hr_on)
            r = d.sync()
            self.assertEqual((r["total"], r["slack"]), (13, None))
            self.assertEqual(d.sources, "HR")
            d2 = Directory({"people": {"hr": {"active_url": "https://x"}}}, self.tmp.name)
            self.assertFalse(d2.hr_on)                                                  # 토큰이 없으면 HR 도 꺼짐
            self.assertFalse(d.due())                                                   # HR 을 방금 받음
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": "xoxb-test"}):              # 나중에 Slack 토큰을 넣으면
            d = Directory({"people": {"slack": {}, "hr": {"active_url": "https://x"}}}, self.tmp.name,
                          client_factory=None, hr_client_factory=lambda tok: self.hr, clock=lambda: self.now[0])
            self.assertTrue(d.slack_on)
            self.assertTrue(d.due())                                                    # HR 이 최근이어도 Slack 은 바로 받음


class ReadingTest(unittest.TestCase):
    def test_korean_romanization(self):
        cases = [("Jimin", "한지민", "지민"), ("Haneul", "김하늘", "하늘"), ("Seoyeon", "박서연", "서연"),
                 ("Young", "김영", "영"), ("Kyung", "이경", "경"), ("Joon", "박준", "준"), ("Chulsoo", "김철수", "철수"),
                 ("Hyun", "최현", "현"), ("Sunwoo", "남궁선우", "선우"), ("Minjun Choi", "최민준", "민준"),
                 ("Ji-min", "한지민", "지민"), ("hanjimin", "한지민", "한지민")]
        for en, ko, want in cases:
            with self.subTest(en=en):
                self.assertEqual(korean_reading(en, ko), want)
        self.assertEqual(korean_reading("Ben", "이범용"), "")                       # 로마자 표기가 아님
        self.assertEqual(korean_reading("Jimin", ""), "")

    def test_order_and_sources(self):
        self.assertEqual(reading("Ben", "이범용"), ("벤", "dict"))
        self.assertEqual(reading("Jimin", "한지민"), ("지민", "korean"))
        self.assertEqual(reading("Chris", "정우진"), ("크리스", "dict"))
        self.assertEqual(reading("Kadin", "김철수"), ("케이딘", "rule"))
        self.assertEqual(reading("Kadin", "김철수", {"KADIN": "케이든"}), ("케이든", "override"))  # 대소문자 무시
        self.assertEqual(reading("Sean Kadin", ""), ("숀 케이딘", "rule"))             # 사전에 없는 낱말이 있으면 추정
        self.assertEqual(reading("", "김철수"), ("", ""))
        self.assertEqual(reading("홍길동", "홍길동"), ("", ""))

    def test_rule_reading(self):
        cases = {"Kaden": "케이던", "Jason": "제이슨", "Mike": "마이크", "Rick": "릭", "Bob": "봅", "Ella": "엘라",
                 "Walter": "월터", "Shane": "셰인", "Hugo": "휴고", "Nolan": "놀런", "Jasper": "재스퍼", "Harvey": "하비",
                 "Wesley": "웨슬리", "Quinn": "퀸", "Rex": "렉스", "Chase": "체이스", "Justin": "저스틴", "Luna": "루나"}
        for en, want in cases.items():
            with self.subTest(en=en):
                self.assertEqual(rule_reading(en), want)

    def test_rule_never_crashes(self):
        import random
        rnd = random.Random(7)
        self.assertTrue(rule_reading("Kangin").endswith("인"))                      # ng + 모음 → 받침 ㅇ + 인
        for w in ["ng", "Ngoc", "x", "qu", "sh", "wy", "yy", "eee", "rrr", "ll", "tchx", "Hong-gi", "Nguyen"]:
            self.assertIsInstance(rule_reading(w), str, w)
        for _ in range(3000):
            w = "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(rnd.randint(1, 9)))
            s = rule_reading(w)
            self.assertTrue(all("가" <= ch <= "힣" for ch in s), (w, s))


class DirectoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.now = [1_800_000_000.0]
        self.fake = FakeClient()
        self.fake.members = [member("U1", "김하늘", "Haneul Kim", "haneul@example.com"),
                             member("U2", "이도윤", "Doyun", "doyun@example.com", status=("연차 사용 중", "")),
                             member("B1", "bot", bot=True)]
        self.fake.fields = {"U1": {"F1": {"value": "hkim"}, "F2": {"value": "7층 A-12"}}}

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, **conf):
        conf = {"slack": {"fields": {"ldap": "LDAP", "seat": "자리"}}, **conf}
        return Directory({"people": conf}, self.tmp.name, client_factory=lambda token: self.fake,
                         clock=lambda: self.now[0], sleep=lambda s: None)

    def test_disabled_without_config(self):
        self.assertFalse(Directory({}, self.tmp.name).enabled)

    def test_baseline_then_join_leave_reactivate(self):
        d = self.make()
        r = d.sync()
        self.assertEqual((r["total"], r["joined"]), (2, 0))                  # 처음 목록은 기준점 (봇 제외)
        self.assertEqual(d.changes(), [])
        self.now[0] += 86400
        self.fake.members.append(member("U3", "박서연", email="seo@example.com"))
        self.assertEqual(d.sync()["joined"], 1)
        self.assertTrue(d.get("U3", live=False)[0]["new"])
        self.assertFalse(d.get("U1", live=False)[0]["new"])                  # 기준점 사람은 신규 아님
        self.now[0] += 86400
        self.fake.members[0] = member("U1", "김하늘", email="haneul@example.com", deleted=True)
        del self.fake.members[1]                                             # U2: 목록에서 아예 사라짐
        r = d.sync()
        self.assertEqual(r["left"], 2)
        self.assertTrue(d.state["people"]["U2"]["gone"])
        self.assertEqual({p["slack_id"] for p in d.people(filt="left")}, {"U1", "U2"})
        self.now[0] += 86400
        self.fake.members.insert(0, member("U1", "김하늘", email="haneul@example.com"))
        self.assertEqual(d.sync()["reactivated"], 1)
        self.assertEqual([c["type"] for c in d.changes()], ["reactivated", "left", "left", "joined"])
        self.now[0] += 31 * 86400
        self.assertFalse(d.get("U3", live=False)[0]["new"])                  # new_days(30일) 지나면 신규 아님
        d2 = self.make()                                                     # 저장된 상태를 다시 읽음
        self.assertEqual(len(d2.changes(3650)), 4)

    def test_hire_leave_dates(self):
        self.fake.labels = {**LABELS, "F3": "입사일"}
        self.fake.fields = {"U1": {"F3": {"value": "2018.03.02"}}}
        d = self.make(slack={"fields": {"ldap": "LDAP", "hire_date": "입사일"}})
        d.sync()
        u1, u2 = d.get("U1", live=False)[0], d.get("U2", live=False)[0]
        self.assertEqual((u1["hire_date"], u1["hire_src"]), ("2018-03-02", "프로필"))
        self.assertNotIn("hire_date", u1["extra"])
        self.assertEqual((u2["hire_date"], u2["months"]), ("", None))           # 첫 수집 때부터 있던 사람은 모름
        self.now[0] += 40 * 86400
        self.fake.members.append(member("U3", "박서연", email="seo@example.com"))
        d.sync()
        u3 = d.get("U3", live=False)[0]
        self.assertEqual((u3["hire_src"], u3["months"]), ("Slack 처음 확인 (추정)", 0))
        self.now[0] += 70 * 86400
        self.fake.members = [m for m in self.fake.members if m["id"] != "U3"]
        d.sync()
        self.now[0] += 100 * 86400                                              # 퇴사 뒤로는 개월 수가 늘지 않음
        u3 = d.get("U3", live=False)[0]
        self.assertEqual((u3["leave_src"], u3["months"]), ("Slack 비활성 확인 (추정)", 2))

    def test_fields_and_status(self):
        d = self.make()
        d.sync()
        u1, u2 = d.get("U1", live=False)[0], d.get("U2", live=False)[0]
        self.assertEqual((u1["ldap"], u1["seat"], u1["dm_app"]), ("hkim", "7층 A-12", "slack://user?team=T1&id=U1"))
        self.assertTrue(u2["vacation"])                                      # '연차 사용 중' → 휴가
        self.assertEqual([p["slack_id"] for p in d.people(filt="vacation")], ["U2"])
        self.assertEqual([p["slack_id"] for p in d.people("hkim")], ["U1"])  # LDAP 으로 찾기
        self.assertEqual([p["slack_id"] for p in d.people("doyun EXAMPLE")], ["U2"])
        self.assertEqual(d.counts()["vacation"], 1)

    def test_meeting_and_short_keywords(self):
        d = self.make()
        self.fake.members = [member("U1", "a", status=("In a meeting", ":spiral_calendar_pad:")),
                             member("U2", "b", status=("office tour", "")),          # 'off' 는 낱말 전체만
                             member("U3", "c", status=("OOO", ""))]
        d.sync()
        got = {p["slack_id"]: (p["meeting"], p["vacation"]) for p in d.people()}
        self.assertEqual(got, {"U1": (True, False), "U2": (False, False), "U3": (False, True)})

    def test_profile_fields_fetched_once_per_period(self):
        d = self.make(fields_hours=24)
        d.sync()
        self.assertEqual(sorted(self.fake.profile_calls), ["U1", "U2"])     # 봇 제외
        self.fake.profile_calls.clear()
        self.now[0] += 3600
        d.sync()
        self.assertEqual(self.fake.profile_calls, [])                         # 24시간 안에는 다시 읽지 않고 유지
        self.assertEqual(d.get("U1", live=False)[0]["ldap"], "hkim")
        self.now[0] += 86400
        d.sync()
        self.assertEqual(len(self.fake.profile_calls), 2)

    def test_missing_profile_scope_is_a_warning(self):
        self.fake.label_error = "missing_scope"
        d = self.make()
        self.assertEqual(d.sync()["total"], 2)
        self.assertTrue(any("users.profile:read" in w for w in d.warnings))
        self.assertEqual(d.error, "")

    def test_ldap_from_email_option(self):
        d = Directory({"people": {"slack": {"ldap_from_email": True}}}, self.tmp.name,
                      client_factory=lambda t: self.fake, clock=lambda: self.now[0])
        d.sync()
        u2 = d.get("U2", live=False)[0]
        self.assertEqual((u2["ldap"], u2["ldap_guess"]), ("doyun", True))

    def test_live_status_cached_and_fallback(self):
        d = self.make()
        d.sync()
        self.fake.members[0]["profile"]["status_text"] = "회의 중"
        p, err = d.get("U1")
        self.assertEqual((p["meeting"], p["presence"], err), (True, "active", ""))
        d.get("U1")
        self.assertEqual(len(self.fake.presence_calls), 1)                   # 2분 캐시
        self.now[0] += 300
        self.fake.fail_live = True
        p, err = d.get("U1")
        self.assertTrue(err)
        self.assertEqual(p["name_ko"], "김하늘")                             # 실패하면 저장된 값

    def test_sync_error_recorded(self):
        d = self.make()
        self.fake.users = lambda: (_ for _ in ()).throw(SlackApiError("invalid_auth"))
        with self.assertRaises(SlackApiError):
            d.sync()
        self.assertIn("토큰", d.error)

    def test_token_from_env_only(self):
        d = self.make()
        with mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": "xoxb-x"}):
            self.assertEqual(d.token, "xoxb-x")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(d.token, "")


class PeoplePageTest(unittest.TestCase):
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

    def test_list_and_filters(self):
        body = self.client.get("/people").get_data(as_text=True)
        for s in ("김하늘", "Haneul", "haneul.kim", "본관 7층 A-12", "slack://user?team=T0DEMO&amp;id=U001", "🌴 휴가", "📅 회의"):
            self.assertIn(s, body)
        self.assertNotIn("최민준", body)                                       # 비활성 Slack 계정
        self.assertNotIn("dba-radar", body)                                    # 봇 제외
        left = self.client.get("/people?f=left").get_data(as_text=True)          # HR 에 없는 비활성 Slack 계정은 퇴사에서도 빠짐
        self.assertNotIn("최민준", left)
        self.assertIn('href="?f=left" class="on">퇴사(추정) 0</a>', left)
        self.assertEqual(self.client.get("/people/view?id=U004").status_code, 200)  # 상세 보기는 그대로
        body = self.client.get("/people?q=seoyeon").get_data(as_text=True)
        self.assertIn("박서연", body)
        self.assertNotIn("이도윤", body)
        self.assertIn("임직원", self.client.get("/").get_data(as_text=True))   # 메뉴

    def test_person_detail_live(self):
        r = self.client.get("/people/view?id=U003")
        body = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("● 활성", body)
        self.assertIn("seoyeon.park@example.com", body)
        self.assertEqual(self.client.get("/people/view?id=nope").status_code, 404)

    def test_hire_leave_months_shown(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn("<th>입사일</th><th>근무</th>", body)                       # 재직 목록엔 퇴사일 칸 없음
        self.assertIn('title="프로필">2018-03-02 ~</td>', body)                      # 재직 중이면 ~
        self.assertIn('data-v="-1">-</td>', body)                                       # 근무 개월을 모르면 -
        self.assertIn('<span class="muted">-</span></td>', body)                        # 입사일을 모르면 -
        self.assertRegex(body, r'data-v="\d+">\d+년( \d+개월)?</td>')
        body = self.client.get("/people?f=left").get_data(as_text=True)
        self.assertIn("<th>입사일</th><th>퇴사일</th><th>근무</th>", body)
        body = self.client.get("/people/view?id=U006").get_data(as_text=True)
        self.assertIn('2023-01-02 ~</span> <span class="muted small">(프로필)', body)    # "2023년 1월 2일" 도 읽음
        self.assertIn("오늘까지", body)
        self.assertNotIn("<th>퇴사일</th>", body)                                    # 재직자는 퇴사일 줄 없음
        body = self.client.get("/people/view?id=U004").get_data(as_text=True)      # 첫 수집 때 이미 비활성 → 모름
        self.assertIn("<th>퇴사일</th><td>모름</td>", body)

    def test_grouped_by_department(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn("<h1>임직원 ", body)
        self.assertIn("👤 임직원", body)
        self.assertNotIn("사람 찾기", body)
        heads = re.findall(r'<tr class="grp-head" data-group="([^"]+)"', body)
        self.assertEqual(heads, ["DB운영팀", "백엔드개발팀", "인프라운영팀", "플랫폼팀", "협력사"])   # 부서 이름순
        db = body.split('data-group="DB운영팀" data-lead="1"')[1].split('class="grp-head"')[0]
        self.assertIn("2명</span>", db)
        self.assertLess(db.index("김하늘"), db.index("정우진"))                                  # 팀장이 팀원보다 먼저
        self.assertEqual(body.count('<tr data-group="DB운영팀">'), 2)
        self.assertIn('data-fold-all="pp" data-v="close">부서만 보기', body)

    def test_single_search_box_like_other_pages(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertEqual(body.count('type="search"'), 1)                        # 검색칸은 하나 (다른 메뉴와 같은 표 검색)
        self.assertIn('class="tsearch" data-table="pp"', body)
        self.assertNotIn('name="q"', body)
        self.assertNotIn(">찾기</button>", body)
        self.assertIn('href="?f=left" class="">퇴사(추정)', body)                # 필터 탭은 그대로
        rows = body.split('<div class="toolbar-row">')[1:]                           # 조작줄 두 줄로 정렬
        self.assertEqual(len(rows), 2)
        rows[1] = rows[1].split('<div class="scroll">')[0]
        self.assertIn("지금 다시 받기", rows[0])                                  # 1줄: 필터 탭 + 다시 받기
        self.assertIn('class="tsearch"', rows[1])                                # 2줄: 검색 + CSV + 펼치기
        self.assertIn("부서만 보기", rows[1])
        body = self.client.get("/people?q=hkim&f=all").get_data(as_text=True)   # 예전 주소(?q=)도 동작
        self.assertIn("검색어 <b>hkim</b> 로 걸러진 목록", body)
        self.assertIn('href="?f=all">전체 보기', body)
        self.assertIn('href="?f=left" class="">퇴사(추정)', body)                # 탭을 누르면 검색어는 지움

    def test_name_column_merges_english_status_and_dm(self):
        body = self.client.get("/people").get_data(as_text=True)
        head = re.search(r"<thead><tr>(.*?)</tr></thead>", body).group(1)
        self.assertEqual(re.findall(r"<th>([^<]+)</th>", head),
                         ["이름", "메일 / LDAP", "전화 / 자리", "부서/직책", "입사일", "근무"])   # 영어 이름 · 상태 · Slack · LDAP · 자리 칸 없음
        self.assertIn('colspan="6"', body)
        row = body.split("view?id=U006\"")[1].split("</td>")[0]                       # 정우진 행의 이름 칸
        self.assertIn('class="pp-en">Chris', row)                              # 영어 이름 (읽기)
        self.assertIn("(크리스)", row)
        self.assertIn(">DM</a>", row)                                          # Slack DM 도 같은 칸
        cells = [b.split("</td>")[0] for b in body.split('class="nowrap pp-who"')[1:]]
        self.assertTrue(any("🌴 휴가" in c or "📅 회의" in c for c in cells))      # 상태도 같은 칸
        self.assertIn('<th>입사일</th><th>퇴사일</th><th>근무</th></tr>',
                      self.client.get("/people?f=all").get_data(as_text=True))
        self.assertIn('colspan="7"', self.client.get("/people?f=all").get_data(as_text=True))

    def test_email_ldap_phone_seat_cells(self):
        body = self.client.get("/people?f=all").get_data(as_text=True)
        row = body.split('view?id=U006"')[1].split("</tr>")[0]                 # 정우진: 메일 앞부분과 LDAP 가 같아도 LDAP 를 보여 줌
        self.assertIn('<a href="mailto:chris.jung@example.com">chris.jung@example.com</a>', row)
        self.assertIn('<span class="pp-tag-k">LDAP</span>chris.jung</span>', row)
        self.assertIn('<span class="mono">010-0000-0006</span> <span class="pp-tag" title="자리"><span class="pp-tag-k">자리</span>본관 7층 A-20</span>', row)
        self.assertLess(row.index("(크리스)"), row.index(">DM</a>"))           # DM 은 이름 뒤에 바로 이어서
        row = body.split('view?id=U005"')[1].split("</tr>")[0]                 # Alex: 자리 없음 → 미등록
        self.assertIn('<span class="pp-tag pp-tag-none" title="자리"><span class="pp-tag-k">자리</span>미등록</span>', row)
        self.assertIn('<span class="pp-tag-k">LDAP</span>ex_alex.m</span>', row)   # HR LDAP (메일 앞부분과 달라도 그대로)

    def test_active_is_hr_based_page(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn("재직은 HR 재직 목록 기준", body)
        self.assertIn('class="on">재직 6</a>', body)                               # 데모: Slack 6명 중 HR 재직 6명 (최민준은 비활성)
        self.assertIn('href="?f=guest" class="">외부 인력 1</a>', body)              # "게스트" 대신 "외부 인력"
        self.assertNotIn("게스트 1", body)
        row = body.split('view?id=U005"')[1].split("</td>")[0]
        self.assertIn('title="HR 외부 인력">외부</span>', row)
        body = self.client.get("/people/view?id=U005").get_data(as_text=True)
        self.assertIn('title="HR 외부 인력">외부 인력</span>', body)

    def test_reading_guess_filter_page(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn('href="?f=guess" class="">읽기 추정 0</a>', body)
        body = self.client.get("/people?f=guess").get_data(as_text=True)
        self.assertIn("철자 규칙으로 추정한 사람입니다", body)
        self.assertIn("찾는 사람이 없습니다", body)

    def test_hr_merge_shown(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn("HR · Slack", body)
        self.assertIn('<a href="/people/view?id=hr:1007">한지민</a>', body)
        self.assertIn(">HR만</span>", body)
        self.assertIn('<td class="small">DB운영팀/팀장</td>', body)                       # 김하늘: HR 부서/직책
        self.assertIn("한지민", self.client.get("/people?f=noslack").get_data(as_text=True))
        body = self.client.get("/people/view?id=hr:1007").get_data(as_text=True)
        self.assertIn("출처: HR</span>", body)
        self.assertIn("<th>HR 번호</th>", body)
        self.assertNotIn("<th>Slack ID</th>", body)
        body = self.client.get("/people/view?id=U001").get_data(as_text=True)
        self.assertIn("출처: HR · Slack</span>", body)
        self.assertIn("<th>직급</th><td>팀장</td>", body)

    def test_paired_name_and_reading_shown(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn(">정우진</a>", body)
        self.assertIn('Chris <span class="muted small" title="Slack 이름 발음">(크리스)</span>', body)
        self.assertIn("정우진", self.client.get("/people?q=크리스").get_data(as_text=True))
        body = self.client.get("/people/view?id=U006").get_data(as_text=True)
        self.assertIn("<th>영어 이름 (한글)</th><td>크리스 <span class=\"muted small\">(Slack 이름 발음)", body)
        self.assertIn("<th>한글 이름</th><td>정우진</td>", body)
        self.assertIn("<th>부서/직책</th><td>DB운영팀/팀원</td>", body)
        self.assertIn('class="pp-photo" src="data:image/svg+xml,', body)

    def test_list_dept_role_and_photos(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn("<th>부서/직책</th>", body)
        self.assertIn('<td class="small">DB운영팀/팀원</td>', body)
        self.assertIn('class="pp-thumb" src="data:image/svg+xml,', body)
        self.assertIn('<span class="pp-thumb pp-initial" aria-hidden="true">A</span>', body)  # 사진 없으면 첫 글자
        self.assertIn("정우진", self.client.get("/people?q=DB운영팀").get_data(as_text=True))
        body = self.client.get("/people/view?id=U005").get_data(as_text=True)
        self.assertIn('<span class="pp-photo pp-initial" aria-hidden="true">A</span>', body)

    def test_sync_needs_csrf(self):
        self.assertEqual(self.client.post("/people/sync").status_code, 400)
        body = self.client.get("/people").get_data(as_text=True)
        csrf = re.search(r'name="csrf" value="([^"]+)"', body).group(1)
        r = self.client.post("/people/sync", data={"csrf": csrf})
        self.assertEqual(r.status_code, 302)
        self.assertIn("5", self.client.get(r.headers["Location"]).get_data(as_text=True))

    def test_disabled_page_shows_setup(self):
        from dbaradar.web import core
        saved = core.PEOPLE
        core.PEOPLE = Directory({}, self.tmp.name)
        try:
            body = self.client.get("/people").get_data(as_text=True)
            self.assertIn("SLACK_BOT_TOKEN", body)
            self.assertNotIn("👤 임직원", body)                             # 꺼져 있으면 메뉴 숨김
        finally:
            core.PEOPLE = saved


if __name__ == "__main__":
    unittest.main()
