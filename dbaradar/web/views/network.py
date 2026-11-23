"""접속 검사: 검사 위치 해석 · 직접 검사 · 에이전트 결과 수신 · 판정."""
from __future__ import annotations

import fnmatch
import hmac
import json
import os
import threading
from datetime import datetime, timezone

from flask import Response, abort, redirect, request, url_for

from ... import netcheck
from ..context import fsnap, page
from ..core import ROOT, app, svc


NET_RESULT: dict = {}


NET_LOCK = threading.Lock()


NET_RAW: dict = {}          # 위치 id → 실측 결과 (직접 검사 또는 에이전트 업로드)


NET_DIR = os.path.join("data", "netcheck")


_EC2_LOC: dict = {}         # EC2 위치 정보 캐시 (instance_id → (시각, 정보, 오류))


def _net_file(loc_id: str) -> str:
    safe = "".join(c for c in loc_id if c.isalnum() or c in "-_") or "loc"
    return os.path.join(NET_DIR, f"{safe}.json")


def _net_save(loc_id: str, raw: dict):
    try:
        os.makedirs(NET_DIR, exist_ok=True)
        with open(_net_file(loc_id), "w", encoding="utf-8") as f:
            json.dump({**raw, "at": raw["at"].isoformat()}, f, ensure_ascii=False)
    except OSError:
        app.logger.exception("netcheck result save failed")


def _net_load():
    for loc in netcheck.locations(svc().settings):
        try:
            with open(_net_file(loc["id"]), encoding="utf-8") as f:
                data = json.load(f)
            raw = netcheck.normalize_upload(data)
            raw["via"] = data.get("via", raw["via"])
            NET_RAW[loc["id"]] = raw
        except (OSError, ValueError):
            pass


def net_locs() -> list[dict]:
    """검사 위치 목록 (EC2 위치는 instance_id 로 IP·VPC·보안그룹을 1시간 캐시로 채움)."""
    out = []
    for loc in netcheck.locations(svc().settings):
        if loc["type"] == "ec2" and loc.get("instance_id") and not (loc.get("private_ip") and loc.get("vpc_id")):
            hit = _EC2_LOC.get(loc["instance_id"])
            if not hit or (datetime.now(timezone.utc) - hit[0]).total_seconds() > 3600:
                # account: 이름 하나, 패턴(aws-*), 목록, 또는 생략(전체) — 맞는 계정을 차례로 찾아봄
                want = loc.get("account") or "*"
                pats = want if isinstance(want, list) else [want]
                names = [n for n in svc().by_name if any(fnmatch.fnmatchcase(n, str(p)) for p in pats)]
                info, errs = {}, []
                for n in names:
                    try:
                        info = netcheck.resolve_ec2(loc, svc()._acct(n))
                    except Exception as e:  # noqa: BLE001 - 다른 계정의 인스턴스면 NotFound
                        if "NotFound" not in str(e):
                            errs.append(f"{n}: {type(e).__name__}: {e}"[:200])
                        continue
                    if info:
                        info["account"] = n
                        break
                err = None if info else ("; ".join(errs) or f"{', '.join(names) or want} 계정에서 {loc['instance_id']} 를 찾지 못함")
                hit = (datetime.now(timezone.utc), info, err)
                _EC2_LOC[loc["instance_id"]] = hit
            loc = {**loc, **{k: v for k, v in hit[1].items() if v and (k == "account" or not loc.get(k))}, "resolve_error": hit[2]}
        if loc["type"] == "ecs" and loc.get("instance_id") and not (loc.get("private_ip") and loc.get("vpc_id")):
            hit = _EC2_LOC.get(("ecs", loc["instance_id"]))
            if not hit or (datetime.now(timezone.utc) - hit[0]).total_seconds() > 3600:
                want = loc.get("account") or "*"
                pats = want if isinstance(want, list) else [want]
                accts = [a for a in svc().ali_accounts if any(fnmatch.fnmatchcase(a.name, str(p)) for p in pats)]
                info, errs = {}, []
                for a in accts:
                    try:
                        info = netcheck.resolve_ecs(loc, a)
                    except Exception as e:  # noqa: BLE001
                        errs.append(f"{a.name}: {type(e).__name__}: {e}"[:200])
                        continue
                    if info:
                        info["account"] = a.name
                        break
                err = None if info else ("; ".join(errs) or f"{', '.join(a.name for a in accts) or want} 계정에서 {loc['instance_id']} 를 찾지 못함")
                hit = (datetime.now(timezone.utc), info, err)
                _EC2_LOC[("ecs", loc["instance_id"])] = hit
            loc = {**loc, **{k: v for k, v in hit[1].items() if v and (k == "account" or not loc.get(k))}, "resolve_error": hit[2]}
        out.append(loc)
    return out


def _local_loc():
    return next((l for l in netcheck.locations(svc().settings) if l["mode"] == "local"), None)


def _net_run():
    loc = _local_loc()
    if not loc:
        return
    snap = svc().snapshot()
    raw = netcheck.measure(netcheck.targets(snap["dbs"], snap["sg_index"], svc().settings), svc().settings)
    NET_RAW[loc["id"]] = raw
    _net_save(loc["id"], raw)


def _net_bg():
    """직접 검사를 백그라운드에서 실행 (이미 실행 중이면 무시)."""
    if not _local_loc() or not NET_LOCK.acquire(blocking=False):
        return
    NET_RESULT["running"] = True

    def work():
        try:
            _net_run()
        finally:
            NET_RESULT["running"] = False
            NET_LOCK.release()
    threading.Thread(target=work, name="netcheck", daemon=True).start()


def net_result(force: bool = False):
    """직접 검사 결과 갱신. 처음(결과 없음)만 기다리고, 오래됐거나 [다시 검사] 면 백그라운드로."""
    loc = _local_loc()
    if not loc:
        return
    r = NET_RAW.get(loc["id"])
    if not r:
        with NET_LOCK:
            if not NET_RAW.get(loc["id"]):
                _net_run()
        return
    ttl = int((svc().settings.get("network") or {}).get("cache_seconds", 600))
    if force or (datetime.now(timezone.utc) - r["at"]).total_seconds() > ttl:
        _net_bg()


def net_eval(snap: dict, run_local: bool = False) -> list[dict]:
    """모든 검사 위치의 판정 결과 (화면 필터가 적용된 snap 기준)."""
    if run_local:
        net_result()
    full = svc().snapshot()
    keys = {d["key"] for d in snap["dbs"]}
    tg = [t for t in netcheck.targets(full["dbs"], full["sg_index"], svc().settings) if t["key"] in keys]
    return [netcheck.evaluate(loc, tg, NET_RAW.get(loc["id"]), full["sg_index"]) for loc in net_locs()]


@app.route("/network")
def network():
    snap = fsnap()
    evals = net_eval(snap, run_local=True)
    sel = request.args.get("loc", "")
    verdict = request.args.get("v", "")
    kind = request.args.get("kind", "")
    cur = next((e for e in evals if e["loc"]["id"] == sel), None)
    if cur is None and len(evals) == 1:
        cur = evals[0]
    kinds = sorted({r["kind"] for e in evals for r in e["rows"]})
    common = dict(snap=snap, evals=evals, kind=kind, kinds=kinds, net_running=NET_RESULT.get("running"),
                  VERDICTS=netcheck.VERDICTS, msg=request.args.get("msg", ""),
                  agent_token=bool(os.environ.get("DBARADAR_AGENT_TOKEN")))
    if cur:  # 위치 하나 상세
        rows = [r for r in cur["rows"] if not kind or r["kind"] == kind]
        counts: dict = {}
        for r in rows:
            counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
        rank = {"bad": 0, "warn": 1}
        shown = sorted([r for r in rows if not verdict or r["verdict"] == verdict],
                       key=lambda r: (r["verdict"] not in netcheck.TODO, rank.get(r["verdict_cls"], 2)))
        return page("network.html", net_ttl=int((svc().settings.get("network") or {}).get("cache_seconds", 600)), net_last=max((r["at"] for r in NET_RAW.values()), default=None), cur=cur, rows=shown, counts=counts, verdict=verdict, matrix=None, only="",
                    todo=[r for r in rows if r["verdict"] in netcheck.TODO], **common)
    # 위치별 비교: DB(또는 EC2·VM) 한 줄, 위치마다 접속 유무 한 칸 (엔드포인트가 여러 개면 묶어서 판정)
    grid: dict = {}
    for e in evals:
        for r in e["rows"]:
            if kind and r["kind"] != kind:
                continue
            g = grid.setdefault(r["key"], {"t": r, "targets": {}, "by": {}, "ssh_by": {}, "ssh": None})
            if r.get("svc") == "ssh":  # EC2 원격 접속(SSH)은 DB 포트와 따로
                g["ssh"] = r
                g["ssh_by"].setdefault(e["loc"]["id"], []).append(r)
                continue
            g["t"] = r if g["t"].get("svc") == "ssh" else g["t"]
            g["targets"][(r["host"], r["port"])] = r["what"]
            g["by"].setdefault(e["loc"]["id"], []).append(r)
    loc_by = {e["loc"]["id"]: e["loc"] for e in evals}
    for g in grid.values():
        g["cells"] = {lid: netcheck.reach_cell(loc_by[lid], rows) for lid, rows in g["by"].items()}
        g["ssh_cells"] = {lid: netcheck.reach_cell(loc_by[lid], rows) for lid, rows in g["ssh_by"].items()}
        g["todo"] = any(c["todo"] for c in list(g["cells"].values()) + list(g["ssh_cells"].values()))
    only = request.args.get("only", "")
    items = sorted(grid.values(), key=lambda g: (not g["todo"], g["t"]["account"], g["t"]["region"], g["t"]["label"]))
    if only == "todo":
        items = [g for g in items if g["todo"]]
    sections = [(title, [g for g in items if f(g["t"])]) for title, f in
                (("DB (RDS · Aurora · DocDB)", lambda t: t["kind"] not in ("EC2", "VM") and t.get("cloud", "aws") == "aws"),
                 ("EC2 설치형 DB", lambda t: t["kind"] == "EC2"),
                 ("알리바바 클라우드 DB (RDS · PolarDB · MongoDB)", lambda t: t.get("cloud") == "ali" and t["kind"] != "ECS"),
                 ("알리바바 ECS 설치형 DB", lambda t: t["kind"] == "ECS"),
                 ("사내 VM DB", lambda t: t["kind"] == "VM"))]
    sections = [(t, gs) for t, gs in sections if gs]
    return page("network.html", net_ttl=int((svc().settings.get("network") or {}).get("cache_seconds", 600)), net_last=max((r["at"] for r in NET_RAW.values()), default=None), cur=None, matrix=items, sections=sections, only=only, verdict="", rows=[], counts={},
                todo=[r for e in evals for r in e["todo"] if not kind or r["kind"] == kind], **common)


@app.post("/network/run")
def network_run():
    net_result(force=True)
    nxt = request.form.get("next") or url_for("network")
    return redirect(nxt if nxt.startswith("/") else url_for("network"))


def _agent_payload(loc_id: str) -> dict:
    snap = svc().snapshot()
    conf = svc().settings.get("network") or {}
    return {"location": loc_id, "generated_at": datetime.now(timezone.utc).isoformat(),
            "timeout": float(conf.get("timeout_seconds", 3)),
            "targets": netcheck.agent_targets(netcheck.targets(snap["dbs"], snap["sg_index"], svc().settings))}


def _store_upload(loc_id: str, data: dict) -> int:
    if not any(l["id"] == loc_id for l in netcheck.locations(svc().settings)):
        raise ValueError(f"알 수 없는 검사 위치: {loc_id}")
    raw = netcheck.normalize_upload(data)
    raw["via"] = "agent"
    NET_RAW[loc_id] = raw
    _net_save(loc_id, raw)
    return len(raw["results"])


@app.route("/network/targets.json")
def network_targets():
    loc_id = request.args.get("loc", "")
    body = json.dumps(_agent_payload(loc_id), ensure_ascii=False, indent=1)
    safe = "".join(c for c in loc_id if c.isalnum() or c in "-_") or "all"
    return Response(body, 200, {"Content-Type": "application/json; charset=utf-8",
                                "Content-Disposition": f'attachment; filename="netcheck-targets-{safe}.json"'})


@app.post("/network/upload")
def network_upload():
    loc_id = request.form.get("loc", "")
    f = request.files.get("file")
    try:
        if not f:
            raise ValueError("파일을 선택하세요")
        data = json.loads(f.read(20 * 1024 * 1024).decode("utf-8-sig"))
        msg = f"{_store_upload(loc_id, data)}건 반영"
    except (ValueError, UnicodeDecodeError) as e:
        msg = f"업로드 실패: {e}"
    return redirect(url_for("network", loc=loc_id, msg=msg))


@app.post("/network/clear")
def network_clear():
    loc_id = request.form.get("loc", "")
    NET_RAW.pop(loc_id, None)
    try:
        os.remove(_net_file(loc_id))
    except OSError:
        pass
    return redirect(url_for("network", loc=loc_id))


AGENT_FILES = ("netcheck_agent.py", "netcheck_agent.ps1")


@app.route("/network/agent/<name>")
def network_agent(name):
    if name not in AGENT_FILES:
        abort(404)
    path = os.path.join(ROOT, "tools", name)
    with open(path, "rb") as f:
        body = f.read()
    return Response(body, 200, {"Content-Type": "application/octet-stream",
                                "Content-Disposition": f'attachment; filename="{name}"'})


def _agent_token_ok() -> bool:
    tok = os.environ.get("DBARADAR_AGENT_TOKEN")
    return bool(tok) and hmac.compare_digest(request.headers.get("X-DBARadar-Token", ""), tok)


@app.route("/api/netcheck/targets")
def api_netcheck_targets():
    if not _agent_token_ok():
        return {"error": "에이전트 토큰이 없거나 틀립니다 (서버 환경변수 DBARADAR_AGENT_TOKEN)"}, 403
    return _agent_payload(request.args.get("loc", ""))


@app.post("/api/netcheck/results")
def api_netcheck_results():
    if not _agent_token_ok():
        return {"error": "에이전트 토큰이 없거나 틀립니다 (서버 환경변수 DBARADAR_AGENT_TOKEN)"}, 403
    data = request.get_json(silent=True) or {}
    try:
        n = _store_upload(str(data.get("location") or request.args.get("loc", "")), data)
    except ValueError as e:
        return {"error": str(e)}, 400
    return {"ok": True, "results": n}
