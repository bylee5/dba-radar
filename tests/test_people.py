"""사람 찾기: Slack 사용자 조회 · 입사 · 퇴사 비교 · 화면 (실제 Slack 에는 접속하지 않음)."""
import os
import re
import tempfile
import time
import unittest
from datetime import date, timedelta, timezone
from unittest import mock

from tests import ROOT  # noqa: F401
from dbaradar.people import Directory, SlackApiError, SlackClient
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
        for s in ("김하늘", "Haneul Kim", "haneul.kim", "본관 7층 A-12", "slack://user?team=T0DEMO&amp;id=U001", "🌴 휴가", "📅 회의"):
            self.assertIn(s, body)
        self.assertNotIn("최민준", body)                                       # 비활성 = 퇴사(추정) 탭에만
        self.assertNotIn("dba-radar", body)                                    # 봇 제외
        self.assertIn("최민준", self.client.get("/people?f=left").get_data(as_text=True))
        body = self.client.get("/people?q=seoyeon").get_data(as_text=True)
        self.assertIn("박서연", body)
        self.assertNotIn("이도윤", body)
        self.assertIn("사람 찾기", self.client.get("/").get_data(as_text=True))   # 메뉴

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
        self.assertIn('title="프로필">2018-03-02</td>', body)
        self.assertRegex(body, r'data-v="\d+">\d+년( \d+개월)?</td>')
        body = self.client.get("/people?f=left").get_data(as_text=True)
        self.assertIn("<th>입사일</th><th>퇴사일</th><th>근무</th>", body)
        body = self.client.get("/people/view?id=U006").get_data(as_text=True)
        self.assertIn('2023-01-02</span> <span class="muted small">(프로필)', body)    # "2023년 1월 2일" 도 읽음
        self.assertIn("오늘까지", body)
        self.assertNotIn("<th>퇴사일</th>", body)                                    # 재직자는 퇴사일 줄 없음
        body = self.client.get("/people/view?id=U004").get_data(as_text=True)      # 첫 수집 때 이미 비활성 → 모름
        self.assertIn("<th>퇴사일</th><td>모름</td>", body)

    def test_paired_name_and_reading_shown(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn(">정우진</a>", body)
        self.assertIn('Chris <span class="muted small">(크리스)</span>', body)
        self.assertIn("정우진", self.client.get("/people?q=크리스").get_data(as_text=True))
        body = self.client.get("/people/view?id=U006").get_data(as_text=True)
        self.assertIn("<th>영어 이름 (한글)</th><td>크리스</td>", body)
        self.assertIn("<th>한글 이름</th><td>정우진</td>", body)
        self.assertIn("<th>부서</th><td>DB운영팀</td>", body)
        self.assertIn("<th>직책</th><td>팀원</td>", body)
        self.assertIn('class="pp-photo" src="data:image/svg+xml,', body)

    def test_list_dept_role_and_photos(self):
        body = self.client.get("/people").get_data(as_text=True)
        self.assertIn("<th>부서</th><th>직책</th>", body)
        self.assertRegex(body, r'<td class="small">DB운영팀</td>\s*<td class="small">팀원</td>')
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
            self.assertNotIn("👤 사람 찾기", body)                             # 꺼져 있으면 메뉴 숨김
        finally:
            core.PEOPLE = saved


if __name__ == "__main__":
    unittest.main()
