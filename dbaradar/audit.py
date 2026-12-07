"""감사 로그: 사이트 접속(조회 · 변경) 을 SQLite 에 남긴다.

- 사용자 구분 없이 접속 IP 로 기록한다 (공용 Basic 인증).
- POST 는 폼 값을 함께 남기되, 비밀값(토큰 · URL · 비밀번호 등)은 가린다.
- 보관 기간(기본 180일)이 지난 기록은 자동으로 지운다.
- 인증 실패(401)는 같은 IP 에서 잇따라 오면 한 줄로 묶어 횟수만 늘리고(무차별 대입 · 스캐너로 DB 가 커지지 않도록),
  보관 기간도 짧게(기본 30일) 둔다.
- 제외 주소(/static/ · /api/)라도 변경 요청(POST 등)은 남긴다 — 예: 접속 검사 에이전트의 결과 올리기.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
import threading
import time

RETENTION_DAYS = 180
# 이름에 이 문자열이 들어가거나(SECRET_KEYS) 이 말로 끝나는(SECRET_SUFFIXES) 폼 값은 내용을 남기지 않는다
# (Slack 웹훅 URL · 토큰 · CSRF 등). 알림 음소거의 'key' 처럼 비밀이 아닌 이름은 그대로 남긴다.
SECRET_KEYS = ("csrf", "token", "secret", "password", "passwd", "webhook")
SECRET_SUFFIXES = ("url", "_key")
MAX_VALUE = 200   # 폼 값 한 개당 남기는 최대 글자 수
MAX_FIELD = 2000  # 기록 한 건의 폼 요약 최대 글자 수
# 기록하지 않는 주소 (앞부분 일치): 정적 파일, 화면이 불러오는 데이터 API — 조회(GET 등)만 빼고 변경 요청은 남긴다
EXCLUDE = ("/static/", "/api/")
READ_METHODS = ("GET", "HEAD", "OPTIONS")
PURGE_EVERY = 3600  # 오래된 기록 정리 주기(초)
DENIED_RETENTION_DAYS = 30   # 인증 실패(401) 보관 기간
DENIED_GROUP_SECONDS = 600   # 같은 IP 의 401 이 이 간격 안에 이어지면 한 줄로 묶음
DENIED_TRACK_MAX = 10_000    # 묶기용으로 기억하는 IP 수 상한
COLUMNS = ["id", "at", "ip", "method", "path", "endpoint", "status", "ms", "form", "agent", "count", "last_at"]


def forwarded_ip(remote_addr: str | None, forwarded_for: str | None, proxies: int) -> str:
    """앞단 프록시가 proxies 개일 때의 실제 접속 주소.

    프록시는 X-Forwarded-For 뒤에 '자기에게 접속한 주소'를 덧붙이므로, 믿을 수 있는 건 오른쪽 끝부터 proxies 번째까지다.
    왼쪽(첫) 주소는 클라이언트가 헤더에 넣은 값이라 위조할 수 있다. 주소 수가 모자라면(헤더가 프록시를 거치지 않음)
    직접 접속한 주소를 쓴다.
    """
    if proxies > 0 and forwarded_for:
        parts = [x.strip() for x in forwarded_for.split(",") if x.strip()]
        if len(parts) >= proxies:
            return parts[-proxies]
    return remote_addr or "-"


def mask_form(form) -> str:
    """폼(MultiDict 또는 dict) → 'k=v · k2=***' 요약. 비밀값은 가리고 긴 값은 자른다."""
    parts = []
    items = form.items(multi=True) if hasattr(form, "getlist") else form.items()
    for k, v in items:
        lk = k.lower()
        if any(s in lk for s in SECRET_KEYS) or lk.endswith(SECRET_SUFFIXES):
            v = "***" if v else ""
        else:
            v = str(v).replace("\r", " ").replace("\n", " ")
            if len(v) > MAX_VALUE:
                v = v[:MAX_VALUE] + "…"
        parts.append(f"{k}={v}")
    s = " · ".join(parts)
    return s[:MAX_FIELD] + "…" if len(s) > MAX_FIELD else s


class AuditLog:
    def __init__(self, path: str, retention_days: int = RETENTION_DAYS, enabled: bool = True,
                 trust_proxy: bool | int = False, exclude: tuple[str, ...] = EXCLUDE,
                 denied_retention_days: int = DENIED_RETENTION_DAYS):
        self.path = path
        self.retention_days = max(1, int(retention_days or RETENTION_DAYS))
        self.denied_retention_days = max(1, min(self.retention_days, int(denied_retention_days or DENIED_RETENTION_DAYS)))
        self.enabled = enabled
        # 앞단 프록시 수: false/0 → X-Forwarded-For 무시, true → 1
        self.trust_proxy = int(trust_proxy) if not isinstance(trust_proxy, bool) else (1 if trust_proxy else 0)
        self.trust_proxy = max(0, self.trust_proxy)
        self.exclude = tuple(exclude)
        self.error = ""
        self._lock = threading.Lock()
        self._last_purge = 0.0
        self.denied_group_seconds = DENIED_GROUP_SECONDS
        self._denied: dict[str, tuple[int, float]] = {}  # ip → (묶고 있는 기록 id, 마지막 시각)
        if not enabled:
            return
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self._db() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, ip TEXT, method TEXT, path TEXT, endpoint TEXT,
                status INTEGER, ms INTEGER, form TEXT, agent TEXT);
            CREATE INDEX IF NOT EXISTS ix_audit_at ON audit(at);
            CREATE INDEX IF NOT EXISTS ix_audit_ip ON audit(ip);
            """)
            cols = {r[1] for r in c.execute("PRAGMA table_info(audit)")}
            if "count" not in cols:  # 이전 버전 DB
                c.execute("ALTER TABLE audit ADD COLUMN count INTEGER NOT NULL DEFAULT 1")
            if "last_at" not in cols:
                c.execute("ALTER TABLE audit ADD COLUMN last_at REAL")

    @classmethod
    def from_config(cls, cfg: dict, default_path: str) -> "AuditLog":
        a = cfg.get("audit") or {}
        proxies = a.get("trusted_proxies")
        return cls(a.get("db_path") or default_path, a.get("retention_days", RETENTION_DAYS),
                   a.get("enabled", True), int(proxies) if proxies is not None else bool(a.get("trust_proxy")),
                   tuple(a.get("exclude") or EXCLUDE), a.get("denied_retention_days", DENIED_RETENTION_DAYS))

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    @contextmanager
    def _db(self):
        """연결 → (성공 시) 커밋 → 항상 닫기. 요청마다 쓰므로 연결을 남기지 않는다."""
        c = self._conn()
        try:
            with c:
                yield c
        finally:
            c.close()

    def skip(self, path: str, method: str = "GET") -> bool:
        """기록하지 않을 요청: 꺼져 있거나, 제외 주소의 조회 요청 (제외 주소라도 변경 요청은 남김)."""
        if not self.enabled:
            return True
        return (method or "GET").upper() in READ_METHODS and any(path.startswith(p) for p in self.exclude)

    def client_ip(self, remote_addr: str | None, forwarded_for: str | None) -> str:
        """trust_proxy(앞단 프록시 수)가 있을 때만 X-Forwarded-For 를 쓴다 — 오른쪽부터 프록시 수만큼 (forwarded_ip)."""
        return forwarded_ip(remote_addr, forwarded_for, self.trust_proxy)

    # ------------------------------------------------------------------ 기록
    def record(self, ip: str, method: str, path: str, endpoint: str | None, status: int, ms: int | None = None,
               form: str = "", agent: str = "", at: float | None = None) -> None:
        if not self.enabled:
            return
        now = time.time() if at is None else at
        try:
            with self._lock, self._db() as c:
                if int(status) == 401 and self._group_denied(c, ip, now):
                    pass  # 같은 IP 의 이어진 인증 실패 → 기존 줄의 횟수만 늘림
                else:
                    cur = c.execute("INSERT INTO audit (at, ip, method, path, endpoint, status, ms, form, agent, count, last_at) "
                                    "VALUES (?,?,?,?,?,?,?,?,?,1,?)",
                                    (now, ip, method, path[:1000], endpoint or "", int(status), ms, form,
                                     (agent or "")[:300], now))
                    if int(status) == 401:
                        self._track_denied(ip, cur.lastrowid, now)
                if now - self._last_purge >= PURGE_EVERY:
                    self._purge(c, now)
            self.error = ""
        except sqlite3.Error as e:  # 기록 실패가 화면을 막지 않도록
            self.error = str(e)

    def _group_denied(self, c, ip: str, now: float) -> bool:
        ent = self._denied.get(ip)
        if not ent or now - ent[1] > self.denied_group_seconds:
            return False
        if c.execute("UPDATE audit SET count = count + 1, last_at = ? WHERE id = ?", (now, ent[0])).rowcount != 1:
            return False  # 그 사이 지워짐 → 새 줄
        self._denied[ip] = (ent[0], now)
        return True

    def _track_denied(self, ip: str, row_id: int, now: float) -> None:
        if len(self._denied) >= DENIED_TRACK_MAX:  # 오래된 것부터 정리 (IP 를 바꿔 가며 보내도 메모리가 늘지 않도록)
            self._denied = {k: v for k, v in self._denied.items() if now - v[1] <= self.denied_group_seconds}
            if len(self._denied) >= DENIED_TRACK_MAX:
                self._denied.clear()
        self._denied[ip] = (row_id, now)

    def _purge(self, c, now: float) -> int:
        self._last_purge = now
        return c.execute("DELETE FROM audit WHERE COALESCE(last_at, at) < ? OR (status = 401 AND COALESCE(last_at, at) < ?)",
                         (now - self.retention_days * 86400, now - self.denied_retention_days * 86400)).rowcount

    def purge(self, now: float | None = None) -> int:
        with self._lock, self._db() as c:
            return self._purge(c, time.time() if now is None else now)

    # ------------------------------------------------------------------ 조회
    def _where(self, days, ip, method, q, status):
        sql, args = [], []
        if days:
            sql.append("COALESCE(last_at, at) >= ?")
            args.append(time.time() - float(days) * 86400)
        if ip:
            sql.append("ip = ?")
            args.append(ip)
        if method:
            sql.append("method = ?")
            args.append(method)
        if q:
            sql.append("(path LIKE ? OR form LIKE ? OR agent LIKE ?)")
            args += [f"%{q}%"] * 3
        if status == "error":
            sql.append("status >= 400")
        elif status == "denied":
            sql.append("status IN (401, 403)")
        return (" WHERE " + " AND ".join(sql)) if sql else "", args

    def query(self, days=None, ip=None, method=None, q=None, status=None, limit: int | None = 1000) -> list[dict]:
        if not self.enabled:
            return []
        where, args = self._where(days, ip, method, q, status)
        sql = f"SELECT {', '.join(COLUMNS)} FROM audit{where} ORDER BY COALESCE(last_at, at) DESC, id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        with self._db() as c:
            return [dict(r) for r in c.execute(sql, args)]

    def summary(self, days=None, ip=None, method=None, q=None, status=None) -> dict:
        """조건에 맞는 전체 건수 · 방식별 · 오류 · 인증 실패 건수, IP 별 상위 목록."""
        if not self.enabled:
            return {"total": 0, "get": 0, "post": 0, "error": 0, "denied": 0, "ips": []}
        where, args = self._where(days, ip, method, q, status)
        with self._db() as c:
            # 묶인 인증 실패는 횟수(count)만큼 셈
            r = c.execute("SELECT SUM(count) total, SUM((method='GET') * count) get, SUM((method='POST') * count) post, "
                          "SUM((status >= 400) * count) error, SUM((status IN (401, 403)) * count) denied FROM audit" + where,
                          args).fetchone()
            ips = [dict(x) for x in c.execute(
                f"SELECT ip, SUM(count) n, SUM(method='POST') post, MAX(COALESCE(last_at, at)) last FROM audit{where} "
                "GROUP BY ip ORDER BY n DESC LIMIT 20", args)]
        return {**{k: (r[k] or 0) for k in ("total", "get", "post", "error", "denied")}, "ips": ips}
