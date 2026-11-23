"""보안취약점 (버전 · 보안 패치 · CVE) — 분석은 백그라운드에서."""
from __future__ import annotations

import threading
from datetime import datetime, timezone

from flask import request

from .. import core
from ..context import fsnap, page
from ..core import VERSION_RESULT, app, svc


VERSION_LOCK = threading.Lock()


def version_bg():
    """보안 분석을 백그라운드에서 한 번 실행 (이미 실행 중이면 무시)."""
    if not VERSION_LOCK.acquire(blocking=False):
        return

    def work():
        try:
            version_result()
        except Exception:  # noqa: BLE001 - 대시보드 보조 정보라 실패해도 무시 (보안 화면에서 다시 시도)
            app.logger.exception("version analysis failed")
        finally:
            VERSION_LOCK.release()
    threading.Thread(target=work, name="versions", daemon=True).start()


def version_result(snap=None) -> dict:
    """버전·보안 분석 (AWS 버전 정보는 6시간, NVD 는 디스크 캐시). 화면 요청마다 가볍게 다시 계산."""
    snap = snap or svc().snapshot()
    r = core.VERSIONS.analyze(snap)
    r["at"] = datetime.now(timezone.utc)
    VERSION_RESULT["data"] = r
    return r


@app.route("/versions")
def versions():
    snap = fsnap()
    data = version_result(svc().snapshot())
    keys = {d["key"] for d in snap["dbs"]}
    kind = request.args.get("kind", "")
    verdict = request.args.get("v", "")
    rows = [r for r in data["rows"] if r["key"] in keys and (not kind or r["kind"] == kind)]
    counts: dict = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    vorder = {"urgent": 0, "upgrade": 1, "unknown": 2, "ok": 3}
    shown = sorted([r for r in rows if not verdict or r["verdict"] == verdict], key=lambda r: vorder.get(r["verdict"], 9))
    shown_keys = {r["key"] for r in shown}
    groups = []
    for g in data["groups"]:
        dbs = [r for r in g["dbs"] if r["key"] in shown_keys]
        if dbs:
            groups.append({**g, "dbs": dbs})
    return page("versions.html", snap=snap, ver_at=data.get("at"), data=data, groups=groups, rows=shown, counts=counts, kind=kind,
                verdict=verdict, kinds=sorted({r["kind"] for r in data["rows"]}),
                now=datetime.now(timezone.utc))
