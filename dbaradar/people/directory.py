"""임직원: HR API · Slack 프로필로 사람 목록을 만들고, 주기적으로 받아서 입사 · 퇴사를 가려낸다.

  HR API (people.hr)       이름 · LDAP · 부서 · 직책 · 직급 · 전화 · 내부/외부   refresh_minutes 마다 재직자 목록

  기본 정보(이름 · 메일 · LDAP · 전화 · 자리 · 상태)  refresh_minutes 마다 전체 목록 (users.list)
  사용자 정의 필드(LDAP · 자리 …)                       fields_hours 마다 사람별 프로필 (users.profile.get)
  지금 상태 · 접속 여부                                  상세 화면을 열 때 그때그때 (2분 캐시)

입사 · 퇴사는 전날(지난 조회) 목록과 비교한다 — 처음 조회한 목록은 기준점이라 '신규'로 보지 않는다.
  신규 입사   지난 목록에 없던 사람이 새로 나타남
  퇴사(추정)  HR 재직자 목록에서 빠짐 (HR 이 없거나 HR 에 없는 사람은 Slack 계정 비활성화 · 사라짐)

HR 과 Slack 은 메일 주소(HR Email · CorpEmail = Slack 메일)로 같은 사람을 묶고, 두 곳 값이 다르면 HR 값을 우선한다.
자리 · 휴가 · 회의 · 사진 · DM · 영어 이름 읽기는 HR 에 없으므로 Slack 값을 쓴다.
저장: data/people.json (개인정보 — data/ 는 git 에서 제외)
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from .hr import HrApiError, HrClient
from .reading import SOURCES as READING_SOURCES, reading
from .slack import SlackApiError, SlackClient, custom_fields, normalize, split_title, status_of
from .tenure import tenure

VACATION = {"emojis": [":palm_tree:", ":beach_with_umbrella:", ":desert_island:", ":airplane:", ":face_with_thermometer:"],
            "keywords": ["휴가", "연차", "반차", "병가", "vacation", "out of office", "ooo", "pto", "off"]}
MEETING = {"emojis": [":spiral_calendar_pad:", ":calendar:", ":date:", ":busts_in_silhouette:"],
           "keywords": ["회의", "미팅", "meeting", "in a meeting", "on a call", "통화"]}
FILTERS = [("", "재직"), ("new", "신규 입사"), ("left", "퇴사(추정)"), ("vacation", "휴가"), ("meeting", "회의"),
           ("guest", "외부 인력"), ("all", "전체")]
HR_FILTERS = [("noslack", "HR만"), ("nohr", "Slack만")]
GUESS_FILTER = ("guess", "읽기 추정")  # 영어 이름의 한글 읽기를 철자 규칙으로 추정한 사람 (확인 · 직접 지정용)  # HR 을 켰을 때만: 메일이 안 맞아 한쪽에만 있는 사람
# 부서 안에서 이 순서로 (나머지는 그 뒤, 이름순)
ROLE_ORDER = ["대표", "CEO", "CTO", "부사장", "전무", "상무", "이사", "실장", "그룹장", "센터장", "팀장", "파트장", "리더", "팀원"]
MAX_HR_DROP = 0.3  # 한 번에 재직자 30% 넘게 사라지면 API 이상으로 보고 퇴사 처리하지 않음
BLANK = {"slack_id": "", "team_id": "", "email": "", "name_ko": "", "name_en": "", "name_en_ko": "", "display_name": "",
         "title": "", "phone": "", "deleted": False, "guest": False, "bot": False, "tz": "", "avatar": "", "photo": "",
         "start_date": "", "status_raw": {}, "fields": {}, "first_seen": None, "left_at": None}
KEEP_CHANGES_DAYS = 180
LIVE_TTL = 120


def _match(text: str, emoji: str, rule: dict) -> bool:
    t = (text or "").lower()
    if emoji and emoji in rule.get("emojis", []):
        return True
    for k in rule.get("keywords", []):
        k = str(k).lower()
        # 영어 짧은 낱말(ooo · off · pto)은 통째로 같을 때만, 한글 · 긴 낱말은 부분 일치 (예: '연차 사용 중')
        if k and (t == k or ((len(k) > 3 or _hangul(k)) and k in t)):
            return True
    return False


def _hangul(k: str) -> bool:
    return any("가" <= c <= "힣" for c in k)


class Directory:
    def __init__(self, cfg: dict, data_dir: str, client_factory=None, clock=time.time, sleep=time.sleep,
                 hr_client_factory=None):
        conf = (cfg or {}).get("people") or {}
        self.conf = conf
        self.enabled = bool(conf)
        sc = conf.get("slack") or {}
        self.token_env = sc.get("token_env") or "SLACK_BOT_TOKEN"
        self.field_map = {k: v for k, v in (sc.get("fields") or {}).items() if v}
        self.ldap_from_email = bool(sc.get("ldap_from_email"))
        self.refresh_minutes = max(5, int(conf.get("refresh_minutes") or 60))
        self.fields_hours = max(1, int(conf.get("fields_hours") or 24))
        self.new_days = max(1, int(conf.get("new_days") or 30))
        self.vacation = {**VACATION, **(conf.get("vacation") or {})}
        self.meeting = {**MEETING, **(conf.get("meeting") or {})}
        self.en_reading = {str(k): str(v) for k, v in (conf.get("en_reading") or {}).items() if k and v}
        self.tz = timezone(timedelta(hours=float((cfg or {}).get("display_utc_offset_hours", 9))))
        self.path = os.path.join(data_dir, "people.json")
        self.client_factory = client_factory or (lambda token: SlackClient(token, sleep=sleep))
        self.slack_custom = client_factory is not None
        hc = conf.get("hr") or {}
        self.hr_token_env = hc.get("token_env") or "HR_API_TOKEN"
        self.hr_active_url = hc.get("active_url") or ""
        self.hr_external_url = hc.get("external_url") or ""
        self.hr_enabled = bool(self.hr_active_url)
        self.hr_custom = hr_client_factory is not None
        self.hr_client_factory = hr_client_factory or (
            lambda token: HrClient(token, self.hr_active_url, self.hr_external_url))
        self.hr_error = ""
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()
        self.error = ""
        self.warnings: list[str] = []
        self.syncing = False
        self._live: dict = {}
        self.state = self._load()

    # ------------------------------------------------------------------ 저장
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            st = {}
        return {"synced_at": 0, "fields_at": 0, "people": {}, "changes": [], "hr_synced_at": 0, "hr": {}, **st}

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    @property
    def token(self) -> str:
        return os.environ.get(self.token_env, "")

    @property
    def hr_token(self) -> str:
        return os.environ.get(self.hr_token_env, "")

    @property
    def hr_on(self) -> bool:
        return self.hr_enabled and (bool(self.hr_token) or self.hr_custom)

    @property
    def slack_on(self) -> bool:
        """Slack 토큰이 있을 때 (HR 만 쓰는 경우 Slack 은 건너뜀)."""
        return self.slack_custom or bool(self.token) or not self.hr_enabled

    @property
    def filters(self) -> list:
        return FILTERS[:-1] + (HR_FILTERS if self.hr_enabled else []) + [GUESS_FILTER] + FILTERS[-1:]

    @property
    def sources(self) -> str:
        return " · ".join(s for s, on in (("HR", self.hr_enabled), ("Slack", self.slack_on)) if on)

    # ------------------------------------------------------------------ 조회 · 비교
    def sync(self) -> dict:
        """HR · Slack 전체 목록을 받아 저장하고 입사 · 퇴사를 기록.
        반환: {joined, left, reactivated, total, hr: {...}|None, slack: {...}|None}. 켜진 곳이 모두 실패하면 마지막 오류를 올림."""
        with self.lock:
            self.syncing = True
            try:
                res, errors, tried = {"hr": None, "slack": None}, [], 0
                if self.hr_on:
                    tried += 1
                    try:
                        res["hr"] = self._sync_hr()
                        self.hr_error = ""
                    except HrApiError as e:
                        self.hr_error = str(e)
                        errors.append(e)
                if self.slack_on:
                    tried += 1
                    try:
                        res["slack"] = self._sync()
                        self.error = ""
                    except SlackApiError as e:
                        self.error = str(e)
                        errors.append(e)
                if tried and len(errors) == tried:
                    raise errors[-1]
                return {**(res["slack"] or res["hr"] or {"total": 0, "joined": 0, "left": 0, "reactivated": 0}), **res}
            finally:
                self.syncing = False

    def _sync_hr(self) -> dict:
        now = self.clock()
        rows = self.hr_client_factory(self.hr_token).users()
        prev = self.state.get("hr") or {}
        active_before = sum(1 for h in prev.values() if not h.get("deleted"))
        seen = {h["hr_id"] for h in rows}
        dropped = sum(1 for hid, h in prev.items() if not h.get("deleted") and hid not in seen)
        if not rows or (active_before >= 10 and dropped > active_before * MAX_HR_DROP):
            raise HrApiError(f"HR 재직자 목록이 비정상적으로 줄었습니다 ({active_before}명 → {len(rows)}명) — "
                             "퇴사로 기록하지 않고 이전 목록을 유지합니다")
        baseline = bool(self.state.get("hr_synced_at"))
        people, changes = {}, []
        for h in rows:
            hid = h["hr_id"]
            old = prev.get(hid) or {}
            h["deleted"], h["left_at"] = False, None
            h["first_seen"] = old.get("first_seen") if old else (now if baseline else None)
            if baseline and not old:
                changes.append(self._hr_change("joined", h, now))
            elif old.get("deleted"):
                changes.append(self._hr_change("reactivated", h, now))
            people[hid] = h
        for hid, old in prev.items():  # 재직자 목록에서 빠짐 → 퇴사
            if hid in seen:
                continue
            gone = {**old, "deleted": True}
            if not old.get("deleted"):
                gone["left_at"] = now
                changes.append(self._hr_change("left", gone, now))
            people[hid] = gone
        cutoff = now - KEEP_CHANGES_DAYS * 86400
        self.state.update({"hr_synced_at": now, "hr": people,
                           "changes": [c for c in self.state["changes"] + changes if c["ts"] >= cutoff]})
        self._save()
        kinds = [c["type"] for c in changes]
        return {"total": len(rows), "joined": kinds.count("joined"), "left": kinds.count("left"),
                "reactivated": kinds.count("reactivated")}

    @staticmethod
    def _hr_change(kind: str, h: dict, now: float) -> dict:
        return {"ts": now, "type": kind, "src": "hr", "key": "hr:" + h["hr_id"], "slack_id": "",
                "email": h.get("email", ""), "name": h.get("name_ko") or h.get("name_en") or h.get("ldap") or h["hr_id"]}

    def _sync(self) -> dict:
        now = self.clock()
        client = self.client_factory(self.token)
        members = client.users()
        prev = self.state["people"]
        baseline = bool(self.state["synced_at"])
        warnings = []
        refresh_fields = self.field_map and now - self.state.get("fields_at", 0) >= self.fields_hours * 3600
        labels = {}
        if refresh_fields:
            try:
                labels = client.field_labels()
                missing = [lbl for lbl in self.field_map.values()
                           if str(lbl).strip().lower() not in {(v or "").strip().lower() for v in labels.values()}]
                if missing:
                    warnings.append("Slack 프로필에 없는 사용자 정의 필드: " + ", ".join(missing))
            except SlackApiError as e:
                warnings.append(f"사용자 정의 필드를 읽지 못했습니다 — {e}")
                refresh_fields = False

        people, changes = {}, []
        seen = set()
        for m in members:
            p = normalize(m)
            if p["bot"] or not p["slack_id"]:
                continue
            sid = p["slack_id"]
            seen.add(sid)
            old = prev.get(sid) or {}
            p["fields"] = old.get("fields") or {}
            if refresh_fields and not p["deleted"]:
                try:
                    p["fields"] = custom_fields(client.profile(sid), labels, self.field_map)
                except SlackApiError as e:
                    if e.code in ("missing_scope", "invalid_auth", "token_revoked"):
                        warnings.append(f"사용자 정의 필드를 읽지 못했습니다 — {e}")
                        refresh_fields = False
            p["first_seen"] = old.get("first_seen") if old else (now if baseline else None)
            p["left_at"] = old.get("left_at")
            if baseline and not old and not p["deleted"]:
                changes.append(self._change("joined", p, now))
            elif old and not old.get("deleted") and p["deleted"]:
                p["left_at"] = now
                changes.append(self._change("left", p, now))
            elif old and old.get("deleted") and not p["deleted"]:
                p["left_at"] = None
                changes.append(self._change("reactivated", p, now))
            people[sid] = p
        for sid, old in prev.items():  # 목록에서 아예 사라짐 → 퇴사(추정)로 남겨 둠
            if sid in seen:
                continue
            gone = {**old, "deleted": True, "gone": True}
            if not old.get("deleted"):
                gone["left_at"] = now
                changes.append(self._change("left", gone, now))
            people[sid] = gone

        cutoff = now - KEEP_CHANGES_DAYS * 86400
        self.state.update({"synced_at": now, "fields_at": now if refresh_fields else self.state.get("fields_at", 0),
                           "people": people,
                           "changes": [c for c in self.state["changes"] + changes if c["ts"] >= cutoff]})
        self.warnings = list(dict.fromkeys(warnings))
        self._live.clear()
        self._save()
        kinds = [c["type"] for c in changes]
        return {"total": sum(1 for p in people.values() if not p["deleted"]), "joined": kinds.count("joined"),
                "left": kinds.count("left"), "reactivated": kinds.count("reactivated")}

    @staticmethod
    def _change(kind: str, p: dict, now: float) -> dict:
        return {"ts": now, "type": kind, "src": "slack", "key": p["slack_id"], "slack_id": p["slack_id"],
                "email": p.get("email", ""),
                "name": p.get("name_ko") or p.get("name_en") or p.get("display_name") or p["slack_id"]}

    def due(self) -> bool:
        """켜진 곳 중 하나라도 받을 때가 됐으면 (새로 붙인 Slack 은 HR 을 최근에 받았어도 바로)."""
        lasts = [self.state["synced_at"]] if self.slack_on else []
        lasts += [self.state.get("hr_synced_at", 0)] if self.hr_on else []
        return bool(lasts) and self.clock() - min(lasts) >= self.refresh_minutes * 60

    def start_loop(self) -> None:
        """백그라운드: 시작 즉시 1회 + refresh_minutes 마다."""
        def loop():
            while True:
                if self.due():
                    try:
                        self.sync()
                    except Exception:  # noqa: BLE001  (오류는 self.error 로 화면에 표시)
                        pass
                self.sleep(60)
        threading.Thread(target=loop, name="people-sync", daemon=True).start()

    # ------------------------------------------------------------------ 화면용
    def _pairs(self) -> list[tuple[dict | None, dict | None]]:
        """(Slack 사람, HR 사람) 짝 — 메일 주소로 묶음. 한쪽에만 있으면 다른 쪽은 None."""
        hr = (self.state.get("hr") or {}) if self.hr_enabled else {}
        by_mail: dict = {}
        for h in sorted(hr.values(), key=lambda h: bool(h.get("deleted"))):  # 재직자 먼저
            for m in (h.get("email"), h.get("corp_email")):
                if m:
                    by_mail.setdefault(m, h)
        used, pairs = set(), []
        for p in sorted(self.state["people"].values(), key=lambda p: bool(p.get("deleted"))):  # 활성 계정 먼저
            h = by_mail.get(p.get("email") or "")
            if h and h["hr_id"] not in used:
                used.add(h["hr_id"])
                pairs.append((p, h))
            else:
                pairs.append((p, None))
        pairs += [(None, h) for h in hr.values() if h["hr_id"] not in used]
        return pairs

    def view(self, p: dict | None, h: dict | None = None, live: dict | None = None) -> dict:
        """저장된 사람(Slack · HR) → 화면 표시용 (상태 해석 · LDAP · DM 링크 · 입사일). HR 값이 있으면 HR 우선."""
        now = self.clock()
        p = {**BLANK, **(p or {})}
        st = status_of(live["profile"] if live and live.get("profile") else p.get("status_raw") or {}, now)
        fields = dict(p.get("fields") or {})
        if live and live.get("fields") is not None:
            fields.update(live["fields"])
        ldap = fields.get("ldap", "")
        ldap_guess = False
        if not ldap and self.ldap_from_email and p.get("email"):
            ldap, ldap_guess = p["email"].split("@")[0], True
        team, sid = p.get("team_id", ""), p.get("slack_id", "")
        dept, role = split_title(p.get("title", ""))
        slack_deleted = bool(p.get("deleted"))
        row = {**p, "dept": dept, "role": role, "grade": "", "corp_email": "", "ldap": ldap, "ldap_guess": ldap_guess,
               "seat": fields.get("seat", ""), "name_en_ko": fields.get("name_en_ko") or p.get("name_en_ko", ""),
               "phone": fields.get("phone") or p.get("phone", ""),
               "extra": {k: v for k, v in fields.items()
                         if k not in ("ldap", "seat", "phone", "name_en_ko", "hire_date", "leave_date")},
               "status": st, "vacation": _match(st["text"], st["emoji"], self.vacation),
               "meeting": _match(st["text"], st["emoji"], self.meeting),
               "presence": (live or {}).get("presence", ""),
               "dm_app": f"slack://user?team={team}&id={sid}" if team and sid and not slack_deleted else "",
               "dm_web": f"https://app.slack.com/client/{team}/{sid}" if team and sid and not slack_deleted else "",
               "hr_id": "", "key": sid, "src_slack": bool(sid), "src_hr": False}
        seen_src, gone_src = "Slack 처음 확인 (추정)", "Slack 비활성 확인 (추정)"
        if h:
            row.update({"hr_id": h["hr_id"], "src_hr": True, "key": sid or "hr:" + h["hr_id"],
                        "name_ko": h.get("name_ko") or row["name_ko"], "name_en": h.get("name_en") or row["name_en"],
                        "email": row["email"] or h.get("email", ""), "corp_email": h.get("corp_email", ""),
                        "phone": h.get("phone") or row["phone"], "grade": h.get("grade", ""),
                        "dept": h.get("dept") or row["dept"], "role": h.get("role") or ("" if h.get("dept") else row["role"]),
                        "guest": bool(h.get("external")), "deleted": bool(h.get("deleted")),
                        "first_seen": h.get("first_seen"), "left_at": h.get("left_at")})
            if h.get("ldap"):
                row["ldap"], row["ldap_guess"] = h["ldap"], False
            seen_src, gone_src = "HR 목록에 처음 나타남 (추정)", "HR 재직 목록에서 빠짐 (추정)"
        fs = row["first_seen"]
        row.update(tenure(fields, p.get("start_date", ""), fs, row["left_at"], row["deleted"],
                          datetime.fromtimestamp(now, self.tz).date(), self.tz, seen_src, gone_src))
        row["new"] = bool(fs and now - fs < self.new_days * 86400 and not row["deleted"])
        row["dept_role"] = "/".join(x for x in (row["dept"], row["role"]) if x)  # "DB운영팀/팀원"
        # 영어 이름의 한글 읽기: Slack 이름 발음 → 직접 지정 → 한글 이름 → 사전 → 추정
        if row["name_en_ko"]:
            src = "slack"
        else:
            row["name_en_ko"], src = reading(row["name_en"], row["name_ko"], self.en_reading)
        row["name_en_ko_src"] = src
        row["name_en_ko_label"] = READING_SOURCES.get(src, "")
        return row

    def _rows(self) -> list[dict]:
        """목록용. HR 을 받은 뒤에는 HR 에 없는 비활성 Slack 계정(예전 퇴사자 · 게스트 · 공용 계정)은 뺀다 —
        퇴사는 HR 기준으로만 센다. 상세 보기(get)로는 그대로 열 수 있다."""
        hide_slack_deleted = self.hr_based
        return [self.view(p, h) for p, h in self._pairs()
                if not (hide_slack_deleted and h is None and p and p.get("deleted"))]

    @property
    def hr_based(self) -> bool:
        """HR 을 받은 뒤에는 재직자를 HR 재직 목록 기준으로 센다 (Slack 에만 있는 사람은 'Slack만' · '전체' 에서만)."""
        return self.hr_enabled and bool(self.state.get("hr_synced_at"))

    def _active(self, r: dict) -> bool:
        return not r["deleted"] and (r["src_hr"] or not self.hr_based)

    def people(self, q: str = "", filt: str = "") -> list[dict]:
        rows = self._rows()
        if filt == "left":
            rows = [r for r in rows if r["deleted"]]
        elif filt == "nohr":
            rows = [r for r in rows if not r["deleted"] and not r["src_hr"]]
        elif filt != "all":
            rows = [r for r in rows if self._active(r)]
            if filt == "new":
                rows = [r for r in rows if r["new"]]
            elif filt in ("vacation", "meeting"):
                rows = [r for r in rows if r[filt]]
            elif filt == "guest":
                rows = [r for r in rows if r["guest"]]
            elif filt == "noslack":
                rows = [r for r in rows if not r["src_slack"]]
            elif filt == "guess":
                rows = [r for r in rows if r["name_en_ko_src"] == "rule"]
        if q:
            words = q.lower().split()
            rows = [r for r in rows if all(w in self._haystack(r) for w in words)]
        return sorted(rows, key=self.sort_key)

    @staticmethod
    def sort_key(r: dict) -> tuple:
        """부서별로 모아서 (부서 없음은 맨 뒤) → 부서 안에서는 직책 순 → 이름순."""
        role = r.get("role") or ""
        rank = ROLE_ORDER.index(role) if role in ROLE_ORDER else len(ROLE_ORDER)
        return (not r.get("dept"), (r.get("dept") or "").lower(), rank,
                (r["name_ko"] or r["name_en"] or r["display_name"] or "~").lower())

    @staticmethod
    def _haystack(r: dict) -> str:
        return " ".join(str(x) for x in (r["name_ko"], r["name_en"], r["name_en_ko"], r["display_name"], r["email"],
                                         r["corp_email"], r["ldap"], r["title"], r["dept"], r["role"], r["grade"],
                                         r["phone"], r["seat"], r["slack_id"], *r["extra"].values())).lower()

    def counts(self) -> dict:
        rows = self._rows()
        act = [r for r in rows if self._active(r)]
        out = {"": len(act), "new": sum(r["new"] for r in act), "left": sum(r["deleted"] for r in rows),
               "vacation": sum(r["vacation"] for r in act), "meeting": sum(r["meeting"] for r in act),
               "guest": sum(r["guest"] for r in act), "guess": sum(r["name_en_ko_src"] == "rule" for r in act),
               "all": len(rows)}
        if self.hr_enabled:
            out.update({"noslack": sum(not r["src_slack"] for r in act),
                        "nohr": sum(not r["deleted"] and not r["src_hr"] for r in rows)})
        return out

    def get(self, key: str, live: bool = True) -> tuple[dict | None, str]:
        """사람 하나 — key: Slack ID 또는 "hr:<HR 번호>". live=True 면 지금 상태 · 접속 여부를 Slack 에서 새로 조회.
        반환: (사람, 오류)."""
        pair = next(((p, h) for p, h in self._pairs()
                     if (p and p["slack_id"] == key) or (h and "hr:" + h["hr_id"] == key)), None)
        if not pair:
            return None, ""
        p, h = pair
        if not live or not p or p.get("deleted"):
            return self.view(p, h), ""
        slack_id = p["slack_id"]
        ent = self._live.get(slack_id)
        err = ""
        if not ent or self.clock() - ent[0] > LIVE_TTL:
            data = {}
            client = self.client_factory(self.token)
            try:
                prof = client.profile(slack_id)
                data["profile"] = prof
                if self.field_map:
                    try:
                        labels = client.field_labels()
                        data["fields"] = custom_fields(prof, labels, self.field_map)
                    except SlackApiError:
                        pass
                data["presence"] = client.presence(slack_id)
            except SlackApiError as e:
                err = str(e)
            ent = (self.clock(), data)
            if not err:
                self._live[slack_id] = ent
        return self.view(p, h, ent[1]), err

    def changes(self, days: int = 30) -> list[dict]:
        """입사 · 퇴사 기록. HR 을 켜면 HR 에 있는 사람의 Slack 쪽 기록은 숨김 (HR 기록과 겹치므로)."""
        cutoff = self.clock() - days * 86400
        hr_mails = set()
        if self.hr_enabled and self.state.get("hr_synced_at"):
            for h in self.state["hr"].values():
                hr_mails.update(m for m in (h.get("email"), h.get("corp_email")) if m)
        return sorted((c for c in self.state["changes"] if c["ts"] >= cutoff
                       and not (c.get("src", "slack") == "slack" and c.get("email") in hr_mails)),
                      key=lambda c: -c["ts"])
