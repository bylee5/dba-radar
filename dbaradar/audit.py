"""감사 로그: 사이트 접속(조회 · 변경) 을 SQLite 에 남긴다.

- 사용자 구분 없이 접속 IP 로 기록한다 (공용 Basic 인증).
- POST 는 폼 값을 함께 남기되, 비밀값(토큰 · URL · 비밀번호 등)은 가린다.
- 보관 기간(기본 180일)이 지난 기록은 자동으로 지운다.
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
# 기록하지 않는 주소 (앞부분 일치): 정적 파일, 화면이 불러오는 데이터 API · 접속 검사 에이전트
EXCLUDE = ("/static/", "/api/")
PURGE_EVERY = 3600  # 오래된 기록 정리 주기(초)
COLUMNS = ["id", "at", "ip", "method", "path", "endpoint", "status", "ms", "form", "agent"]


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
                 trust_proxy: bool = False, exclude: tuple[str, ...] = EXCLUDE):
        self.path = path
        self.retention_days = max(1, int(retention_days or RETENTION_DAYS))
        self.enabled = enabled
        self.trust_proxy = trust_proxy
        self.exclude = tuple(exclude)
        self.error = ""
        self._lock = threading.Lock()
        self._last_purge = 0.0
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

    @classmethod
    def from_config(cls, cfg: dict, default_path: str) -> "AuditLog":
        a = cfg.get("audit") or {}
        return cls(a.get("db_path") or default_path, a.get("retention_days", RETENTION_DAYS),
                   a.get("enabled", True), bool(a.get("trust_proxy")), tuple(a.get("exclude") or EXCLUDE))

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

    def skip(self, path: str) -> bool:
        return not self.enabled or any(path.startswith(p) for p in self.exclude)

    def client_ip(self, remote_addr: str | None, forwarded_for: str | None) -> str:
        """trust_proxy 일 때만 X-Forwarded-For 의 첫 주소를 쓴다 (아니면 위조 가능하므로 무시)."""
        if self.trust_proxy and forwarded_for:
            first = forwarded_for.split(",")[0].strip()
            if first:
                return first
        return remote_addr or "-"

    # ------------------------------------------------------------------ 기록
    def record(self, ip: str, method: str, path: str, endpoint: str | None, status: int, ms: int | None = None,
               form: str = "", agent: str = "", at: float | None = None) -> None:
        if not self.enabled:
            return
        now = time.time() if at is None else at
        try:
            with self._lock, self._db() as c:
                c.execute("INSERT INTO audit (at, ip, method, path, endpoint, status, ms, form, agent) "
                          "VALUES (?,?,?,?,?,?,?,?,?)",
                          (now, ip, method, path[:1000], endpoint or "", int(status), ms, form, (agent or "")[:300]))
                if now - self._last_purge >= PURGE_EVERY:
                    self._purge(c, now)
            self.error = ""
        except sqlite3.Error as e:  # 기록 실패가 화면을 막지 않도록
            self.error = str(e)

    def _purge(self, c, now: float) -> int:
        self._last_purge = now
        return c.execute("DELETE FROM audit WHERE at < ?", (now - self.retention_days * 86400,)).rowcount

    def purge(self, now: float | None = None) -> int:
        with self._lock, self._db() as c:
            return self._purge(c, time.time() if now is None else now)

    # ------------------------------------------------------------------ 조회
    def _where(self, days, ip, method, q, status):
        sql, args = [], []
        if days:
            sql.append("at >= ?")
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
        sql = f"SELECT {', '.join(COLUMNS)} FROM audit{where} ORDER BY at DESC, id DESC"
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
            r = c.execute("SELECT COUNT(*) total, SUM(method='GET') get, SUM(method='POST') post, "
                          "SUM(status >= 400) error, SUM(status IN (401, 403)) denied FROM audit" + where, args).fetchone()
            ips = [dict(x) for x in c.execute(
                f"SELECT ip, COUNT(*) n, SUM(method='POST') post, MAX(at) last FROM audit{where} "
                "GROUP BY ip ORDER BY n DESC LIMIT 20", args)]
        return {**{k: (r[k] or 0) for k in ("total", "get", "post", "error", "denied")}, "ips": ips}
