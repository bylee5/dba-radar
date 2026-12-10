"""사내 VMware vSphere(vCenter) 의 DB 서버 VM 조회.

vCenter REST API(vSphere Automation API, 7.0U2+ 의 /api, 그 이전의 /rest)를 읽기 전용으로 사용한다.
- VM 목록 / 전원 상태 / CPU·메모리 / 디스크
- 게스트 정보(VMware Tools 필요): 호스트명, IP, 게스트 OS
- 위치: 데이터센터 / 클러스터 / ESXi 호스트
- vSphere 태그 (범주 DBEngine / DBVersion / DBPort 가 있으면 엔진·버전·포트로 사용)

DB 서버 판별: VM 이름이 name_patterns(기본 *db*, 대소문자 무시) 에 맞는 VM 만.
비밀번호는 설정 파일에 두지 않고 환경변수(password_env)에서 읽는다.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .common import glob_any, guess_engine, make_key


REGION = "on-prem"          # 리전 자리에 표시할 값 (계정 자리는 vCenter 이름)
KIND = "VM"
POWER = {"POWERED_ON": "running", "POWERED_OFF": "stopped", "SUSPENDED": "suspended"}
PORT_ENGINE = {3306: "mysql", 5432: "postgresql", 1521: "oracle", 1433: "sqlserver", 27017: "mongodb"}


# --------------------------------------------------------------------------- REST 클라이언트
class VCenterError(Exception):
    pass


class VCenterClient:
    def __init__(self, conf: dict):
        # https://vc.example/ui 처럼 브라우저 주소를 그대로 넣어도 호스트(:포트)만 사용
        h = str(conf["host"]).strip()
        self.host = (urllib.parse.urlsplit(h if "://" in h else "https://" + h).netloc or h).rstrip("/")
        self.user = conf.get("username") or os.environ.get(conf.get("username_env") or "VCENTER_USER", "")
        self.password = os.environ.get(conf.get("password_env") or "VCENTER_PASSWORD", "")
        self.timeout = float(conf.get("timeout_seconds", 15))
        if conf.get("ca_file"):
            self.ctx = ssl.create_default_context(cafile=conf["ca_file"])
        elif conf.get("verify_ssl", True) is False:
            self.ctx = ssl._create_unverified_context()  # noqa: S323 - 사내 자체 서명 인증서 (설정으로 명시한 경우만)
        else:
            self.ctx = ssl.create_default_context()
        self.token = None
        self.legacy = False

    def _req(self, method, path, body=None, auth=False):
        url = f"https://{self.host}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Accept": "application/json",
                                                                              "User-Agent": "dba-radar"})
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if auth:
            req.add_header("Authorization", "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode())
        elif self.token:
            req.add_header("vmware-api-session-id", self.token)
        with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
            raw = r.read()
        v = json.loads(raw) if raw else None
        return v["value"] if self.legacy and isinstance(v, dict) and "value" in v else v

    def login(self):
        if not self.user or not self.password:
            raise VCenterError("vCenter 계정이 없습니다 (username 설정 + 환경변수 password_env)")
        try:
            self.token = self._req("POST", "/api/session", auth=True)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise VCenterError(_http_msg(e)) from None
            self.legacy = True  # vCenter 6.5 ~ 7.0U1
            try:
                self.token = self._req("POST", "/rest/com/vmware/cis/session", auth=True)
            except urllib.error.HTTPError as e2:
                raise VCenterError(_http_msg(e2)) from None

    def logout(self):
        try:
            self._req("DELETE", "/rest/com/vmware/cis/session" if self.legacy else "/api/session")
        except Exception:  # noqa: BLE001
            pass

    def get(self, path, **params):
        """path 는 /api 기준 (/vcenter/vm 등). legacy 면 /rest 로, 필터 파라미터는 filter. 접두사로 변환."""
        q = []
        for k, v in params.items():
            for x in (v if isinstance(v, (list, tuple)) else [v]):
                q.append(f"{'filter.' + k if self.legacy else k}={urllib.request.quote(str(x))}")
        p = ("/rest" if self.legacy else "/api") + path + ("?" + "&".join(q) if q else "")
        return self._req("GET", p)

    def post(self, path, body):
        return self._req("POST", ("/rest" if self.legacy else "/api") + path, body)


def _http_msg(e: urllib.error.HTTPError) -> str:
    return {401: "인증 실패 (계정·비밀번호 확인)", 403: "권한 없음 (Read-only 역할 필요)"}.get(e.code, f"HTTP {e.code} {e.reason}")


# --------------------------------------------------------------------------- 수집
def _safe(fn, default=None):
    try:
        return fn()
    except Exception:  # noqa: BLE001 - VMware Tools 미설치(503) 등은 해당 항목만 비움
        return default


def fetch(api, conf: dict, port_check=None, seen: dict | None = None) -> list[dict]:
    """vCenter → DB 서버 VM 원본 목록 (api 는 VCenterClient 또는 데모용 가짜).

    DB 서버 판단: ① VM 이름이 name_patterns 에 맞거나 ② (port_check 가 있으면) DB 기본 포트가 열려 있는 VM.
    ② 는 이름이 맞지 않는 VM 의 IP(게스트 정보)를 모두 확인해 포트를 검사한다. 전원이 꺼져 IP 를 모르는 VM 은
    seen(마지막으로 DB 포트가 열려 있던 VM) 에 있으면 유지한다.
    """
    pats = conf.get("name_patterns") or ["*db*"]
    excl = conf.get("exclude_name_patterns") or []
    allv = [v for v in api.get("/vcenter/vm") if not glob_any(v["name"], excl)]
    vms = [{**v, "_by": ["이름"]} for v in allv if glob_any(v["name"], pats)]
    ident_pre: dict[str, dict] = {}
    if port_check:
        rest = [v for v in allv if not glob_any(v["name"], pats)]
        with ThreadPoolExecutor(max_workers=8) as ex:
            idents = list(ex.map(lambda v: _safe(lambda: api.get(f"/vcenter/vm/{v['vm']}/guest/identity"), {}) or {}, rest))
        cand = [(v, i, i.get("ip_address")) for v, i in zip(rest, idents)]
        with ThreadPoolExecutor(max_workers=32) as ex:
            opened = list(ex.map(lambda c: (port_check(c[2]) or {}).get("open") if c[2] else None, cand))
        for (v, i, ip), op in zip(cand, opened):
            if op:
                vms.append({**v, "_by": ["포트"]})
                ident_pre[v["vm"]] = i
            elif op is None and (seen or {}).get(v["vm"]):  # IP 를 모름(전원 꺼짐 · Tools 없음) → 마지막 확인 결과 유지
                vms.append({**v, "_by": ["포트(마지막 확인)"]})
                ident_pre[v["vm"]] = i
    if not vms:
        return []
    ids = {v["vm"] for v in vms}
    loc: dict[str, dict] = {v["vm"]: {"datacenter": "", "cluster": "", "host": ""} for v in vms}
    # 위치: 데이터센터 / 클러스터 / 호스트별로 VM 목록을 필터 조회해서 역매핑
    for kind, list_path, id_key in (("datacenter", "/vcenter/datacenter", "datacenter"),
                                    ("cluster", "/vcenter/cluster", "cluster"), ("host", "/vcenter/host", "host")):
        for obj in _safe(lambda p=list_path: api.get(p), []):
            for v in _safe(lambda k=kind, o=obj, i=id_key: api.get("/vcenter/vm", **{k + "s": o[i]}), []):
                if v["vm"] in ids:
                    loc[v["vm"]][kind] = obj["name"]

    tag_names: dict[str, tuple] = {}
    lock = threading.Lock()

    def tag_info(tid):
        with lock:
            if tid in tag_names:
                return tag_names[tid]
        t = _safe(lambda: api.get(f"/cis/tagging/tag/{tid}"), {}) or {}
        cat = _safe(lambda: api.get(f"/cis/tagging/category/{t['category_id']}"), {}) if t.get("category_id") else {}
        val = ((cat or {}).get("name", ""), t.get("name", ""))
        with lock:
            tag_names[tid] = val
        return val

    def detail(v):
        vm = v["vm"]
        info = _safe(lambda: api.get(f"/vcenter/vm/{vm}"), {}) or {}
        ident = ident_pre.get(vm) or _safe(lambda: api.get(f"/vcenter/vm/{vm}/guest/identity"), {}) or {}
        tags = {}
        if not getattr(api, "legacy", False):
            tids = _safe(lambda: api.post("/cis/tagging/tag-association?action=list-attached-tags",
                                          {"object_id": {"id": vm, "type": "VirtualMachine"}}), []) or []
            for tid in tids:
                cat, name = tag_info(tid)
                k = cat or "tag"
                if name:
                    tags[k] = f"{tags[k]}, {name}" if k in tags else name
        return {**v, "_info": info, "_ident": ident, "_tags": tags, **loc[vm]}

    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(detail, vms))


# --------------------------------------------------------------------------- 포트 / MySQL 버전 확인 (선택)
_PROBE_CACHE: dict[str, tuple[float, dict]] = {}


def _mysql_version(sock) -> str:
    """MySQL/MariaDB 접속 직후 서버가 먼저 보내는 인사 패킷에서 버전 문자열을 읽는다 (로그인하지 않음)."""
    sock.settimeout(2)
    head = sock.recv(4)
    if len(head) < 4:
        return ""
    body = sock.recv(int.from_bytes(head[:3], "little"))
    if not body or body[0] != 10:  # 10 = 프로토콜 v10 인사, 0xff = 접속 거부 오류
        return ""
    return body[1:body.index(b"\0", 1)].decode(errors="replace")


# SQL Server PRELOGIN (TDS 0x12): VERSION + ENCRYPTION(미지원) 옵션만 보내고 응답의 서버 버전을 읽는다 (로그인하지 않음)
_TDS_PRELOGIN = bytes.fromhex(
    "12 01 00 1a 00 00 00 00"   # 헤더: PRELOGIN, EOM, 길이 26
    "00 00 0b 00 06"            # 옵션 VERSION  (오프셋 11, 길이 6)
    "01 00 11 00 01"            # 옵션 ENCRYPTION (오프셋 17, 길이 1)
    "ff"                        # 옵션 끝
    "00 00 00 00 00 00"         # VERSION 값 (클라이언트 0)
    "02")                       # ENCRYPT_NOT_SUP

MSSQL_RELEASE = {16: "2022", 15: "2019", 14: "2017", 13: "2016", 12: "2014", 11: "2012", 10: "2008", 9: "2005"}


def _mssql_version(sock) -> str:
    """'15.0.4153' 형식. SQL Server 가 아니거나 응답이 이상하면 ''."""
    sock.settimeout(2)
    sock.sendall(_TDS_PRELOGIN)
    data = b""
    while len(data) < 8 or len(data) < int.from_bytes(data[2:4], "big"):
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    if len(data) < 9 or data[0] != 0x04:  # 0x04 = 표 형식 응답
        return ""
    body, i = data[8:], 0
    while i + 5 <= len(body) and body[i] != 0xFF:
        tok, off, ln = body[i], int.from_bytes(body[i + 1:i + 3], "big"), int.from_bytes(body[i + 3:i + 5], "big")
        if tok == 0x00 and ln >= 4 and off + 4 <= len(body):
            v = body[off:off + 4]
            return f"{v[0]}.{v[1]}.{int.from_bytes(v[2:4], 'big')}"
        i += 5
    return ""


def probe(ip: str, ports, timeout: float, cache_hours: float) -> dict:
    """열린 DB 포트와 버전 배너(MySQL 계열 인사 패킷 · SQL Server PRELOGIN). 같은 IP 는 cache_hours 동안 다시 접속하지 않는다."""
    ent = _PROBE_CACHE.get(ip)
    if ent and time.time() - ent[0] < cache_hours * 3600:
        want = {int(p) for p in ports}  # 설정에서 뺀 포트는 저장된 결과에 있어도 무시
        return {**ent[1], "open": [p for p in ent[1].get("open") or [] if p in want]}
    out = {"open": [], "banner": "", "mssql": ""}
    for p in ports:
        try:
            with socket.create_connection((ip, int(p)), timeout=timeout) as s:
                out["open"].append(int(p))
                if int(p) == 3306 and not out["banner"]:
                    out["banner"] = _safe(lambda: _mysql_version(s), "") or ""
                elif int(p) == 1433 and not out["mssql"]:
                    out["mssql"] = _safe(lambda: _mssql_version(s), "") or ""
        except OSError:
            continue
    _PROBE_CACHE[ip] = (time.time(), out)
    return out


def _parse_mysql_banner(b: str) -> tuple[str, str]:
    """'8.0.35-log' → (mysql, 8.0.35), '5.5.5-10.6.12-MariaDB' → (mariadb, 10.6.12)"""
    if "mariadb" in b.lower():
        parts = b.split("-")
        ver = parts[1] if b.startswith("5.5.5-") and len(parts) > 1 else parts[0]
        return "mariadb", ver
    return "mysql", b.split("-")[0]


# --------------------------------------------------------------------------- 행 변환
def to_rows(vc: dict, raw: list[dict], probe_fn=None) -> list[dict]:
    name_vc = vc["name"]
    over = {str(k).lower(): v for k, v in (vc.get("overrides") or {}).items()}
    rows = []
    for v in raw:
        info, ident, tags = v.get("_info") or {}, v.get("_ident") or {}, v.get("_tags") or {}
        o = over.get(v["name"].lower(), {})
        ip = o.get("ip") or ident.get("ip_address")
        engine = (o.get("engine") or tags.get("DBEngine") or "").strip().lower()
        src = ("설정" if o.get("engine") else "태그") if engine else "이름"
        engine = guess_engine(engine) if engine else guess_engine(v["name"])
        version = str(o.get("version") or tags.get("DBVersion") or "").strip()
        port = str(o.get("port") or tags.get("DBPort") or "").strip()
        by = v.get("_by") or ["이름"]
        match = ("이름 패턴 " + v["name"]) if "이름" in by else ("DB 기본 포트" + (" (꺼져 있어 마지막 확인 결과)" if "마지막" in by[0] else ""))
        status = POWER.get(v.get("power_state"), str(v.get("power_state") or "").lower())
        extra: list[dict] = []  # 주 엔진 외에 열려 있는 다른 DB 포트 (엔진 · 버전 · 포트)
        if probe_fn and ip and status == "running" and (engine == "unknown" or not version or not port):
            pr = probe_fn(ip)
            # 열린 포트가 여러 개면: 배너로 확인된 엔진 → 이름으로 추정한 엔진의 기본 포트 → 설정한 포트 순서
            hit = None
            if pr.get("banner"):
                e2, v2 = _parse_mysql_banner(pr["banner"])
                hit = (3306, e2, v2, "포트 3306 인사 패킷")
            elif pr.get("mssql"):
                hit = (1433, "sqlserver", pr["mssql"], "포트 1433 PRELOGIN")
            elif pr["open"]:
                same = [p for p in pr["open"] if PORT_ENGINE.get(p) == engine]
                p0 = same[0] if same else pr["open"][0]
                hit = (p0, PORT_ENGINE.get(p0, "unknown"), "", f"포트 {p0} 열림")
            if hit:
                hp, he, hv, how = hit
                # 이름으로만 추정한 엔진의 포트가 닫혀 있으면 실제 열린 포트 쪽을 따른다
                name_only = src == "이름" and not any(PORT_ENGINE.get(p) == engine for p in pr["open"]) \
                    and not (engine == "mariadb" and pr.get("banner"))
                if engine == "unknown" or name_only:
                    engine, src = he, how
                if he == engine:
                    version = version or hv
                    port = port or str(hp)
            for p0 in pr["open"]:
                if port and str(p0) == str(port):
                    continue
                e0, v0 = PORT_ENGINE.get(p0, "unknown"), ""
                if p0 == 3306 and pr.get("banner"):
                    e0, v0 = _parse_mysql_banner(pr["banner"])
                elif p0 == 1433 and pr.get("mssql"):
                    v0 = pr["mssql"]
                extra.append({"engine": e0, "version": v0, "port": str(p0)})
            if pr["open"]:
                match += f' · 열린 포트 {", ".join(map(str, pr["open"]))}'
                if pr.get("mssql"):
                    match += f' · SQL Server {pr["mssql"]}'
                elif pr.get("banner"):
                    match += f' · MySQL 인사 {pr["banner"]}'
            elif probe_fn:
                match += " · DB 기본 포트 응답 없음"
        disks = (info.get("disks") or {}) if isinstance(info.get("disks"), dict) else {}
        if not disks and isinstance(info.get("disks"), list):  # legacy 형식: [{key, value}]
            disks = {d["key"]: d["value"] for d in info["disks"]}
        gib = [round(d.get("capacity", 0) / 1024 ** 3) for d in disks.values() if d.get("capacity")]
        cpu = (info.get("cpu") or {}).get("count") or v.get("cpu_count")
        mem = (info.get("memory") or {}).get("size_MiB") or v.get("memory_size_MiB")
        spec = " / ".join(x for x in [f"{cpu} vCPU" if cpu else "", f"{mem / 1024:g} GiB" if mem else ""] if x)
        os_name = ((ident.get("full_name") or {}).get("default_message") or ident.get("name")
                   or info.get("guest_OS") or "")
        location = " / ".join(x for x in (v.get("datacenter"), v.get("cluster")) if x)
        rows.append({
            "match": match, "engine_source": src if engine != "unknown" else "",
            "detect_by": "이름" if "이름" in by else "포트", "extra_engines": extra,
            "key": make_key(name_vc, REGION, KIND, "instance", v["vm"]),
            "account": name_vc, "account_id": vc.get("host", ""), "region": REGION,
            "kind": KIND, "role": "instance", "id": v["vm"], "name": v["name"],
            "arn": None, "engine": engine, "engine_version": version,
            "class": spec, "spec": os_name, "status": status,
            "endpoint": o.get("host") or ident.get("host_name") or None, "reader_endpoint": None,
            "port": port, "extra_endpoints": [],
            "private_ip": ip, "public_ip": None,
            "storage": ", ".join(f"{g} GiB" for g in gib), "multi_az": None, "az": v.get("host") or "",
            "vpc_id": "", "vpc_name": location, "subnet_group": None, "subnets": [],
            "security_groups": [], "public": False, "encrypted": None,
            "backup_retention": None, "log_exports": [], "parameter_group": None,
            "members": [], "cluster_id": None, "deletion_protection": None,
            "maintenance_window": None, "backup_window": None, "auto_minor_upgrade": None,
            "ca_cert": None, "ca_valid_till": None, "created": None, "tags": tags,
            "os": os_name, "datacenter": v.get("datacenter", ""), "vm_cluster": v.get("cluster", ""),
            "esxi_host": v.get("host", ""), "vcenter": vc.get("host", ""),
            "tools_ok": bool(ident), "raw": {"vm": v["vm"], "power_state": v.get("power_state")},
        })
    return rows


def _cache_path(vc: dict) -> str:
    return (vc.get("probe") or {}).get("cache_file") or os.path.join("data", "vm_probe.json")


def _load_cache(vc: dict) -> dict:
    """{'ip': {ip: [at, result]}, 'seen': {vm_id: [열린 포트]}} — 파일이 없거나 깨졌으면 빈 값."""
    try:
        with open(_cache_path(vc), encoding="utf-8") as f:
            d = json.load(f)
        for ip, (at, r) in (d.get("ip") or {}).items():
            if ip not in _PROBE_CACHE or _PROBE_CACHE[ip][0] < at:
                _PROBE_CACHE[ip] = (at, r)
        return d.get("seen") or {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_cache(vc: dict, seen: dict):
    try:
        path = _cache_path(vc)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ip": {ip: [at, r] for ip, (at, r) in _PROBE_CACHE.items()}, "seen": seen}, f)
        os.replace(tmp, path)
    except OSError:
        pass


def collect(vc: dict, client_factory=VCenterClient) -> list[dict]:
    """vCenter 한 대 → DB VM 행 목록. 예외는 호출자(Service)가 오류로 표시."""
    pconf = vc.get("probe") or {}
    probe_fn = None
    seen: dict = {}
    if pconf.get("enabled"):
        ports = pconf.get("ports") or list(PORT_ENGINE)
        to, hours = float(pconf.get("timeout_seconds", 2)), float(pconf.get("cache_hours", 24))
        probe_fn = lambda ip: probe(ip, ports, to, hours)  # noqa: E731
        want = {int(p) for p in ports}
        seen = {k: [p for p in x if p in want] for k, x in _load_cache(vc).items()}
        seen = {k: x for k, x in seen.items() if x}
    discover = probe_fn if probe_fn and pconf.get("discover", True) else None
    api = client_factory(vc)
    api.login()
    try:
        raw = fetch(api, vc, discover, seen)
    finally:
        api.logout()
    if probe_fn:
        live = {v["vm"] for v in raw}
        for v in raw:
            ip = (v.get("_ident") or {}).get("ip_address")
            if ip and ip in _PROBE_CACHE:
                op = _PROBE_CACHE[ip][1].get("open") or []
                if op:
                    seen[v["vm"]] = op
                elif "포트" in (v.get("_by") or [""])[0]:
                    seen.pop(v["vm"], None)
        seen = {k: x for k, x in seen.items() if k in live}  # 삭제된 VM 정리
        _save_cache(vc, seen)
    if probe_fn:
        ips = {(v.get("_ident") or {}).get("ip_address") for v in raw} - {None}
        with ThreadPoolExecutor(max_workers=16) as ex:
            list(ex.map(probe_fn, ips))  # 병렬로 미리 채워 두고 to_rows 에서는 캐시 사용
    return to_rows(vc, raw, probe_fn)


def vcenters(settings: dict) -> list[dict]:
    """설정의 vmware: 항목 (단일 dict 또는 리스트). 이름이 없으면 호스트명."""
    v = settings.get("vmware") or []
    items = [v] if isinstance(v, dict) else list(v)
    return [{**x, "name": x.get("name") or x.get("host", "vcenter")} for x in items if x.get("host")]


# --------------------------------------------------------------------------- 서버 상태 (vim25 SOAP)
# REST(vSphere Automation) API 에는 실시간 사용률이 없어, 서버 상태 화면은 vCenter 의 SOAP API(/sdk)로
# VM 의 quickStats(CPU · 활성 메모리)와 VMware Tools 가 알려 주는 게스트 디스크를 한 번에 읽는다 (읽기 전용).
VIM_PROPS = ["runtime.powerState", "summary.quickStats.overallCpuUsage", "summary.runtime.maxCpuUsage",
             "summary.quickStats.guestMemoryUsage", "summary.config.memorySizeMB", "guest.disk"]


def _xml_escape(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name):
    return next((c for c in el if _local(c.tag) == name), None)


def _children(el, name):
    return [c for c in el if _local(c.tag) == name]


class VimClient:
    """vCenter vim25 SOAP (표준 라이브러리만 사용). http(url, body, headers) → (status, headers, bytes) 로 바꿔 끼울 수 있다."""

    def __init__(self, conf: dict, http=None):
        base = VCenterClient(conf)  # 호스트 · 계정 · 인증서 설정을 그대로 쓴다
        self.host, self.user, self.password = base.host, base.user, base.password
        self.timeout, self.ctx = base.timeout, base.ctx
        self.http = http or self._urlopen
        self.cookie = ""

    def _urlopen(self, url, body, headers):
        req = urllib.request.Request(url, data=body, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), e.read()

    def call(self, body: str):
        import xml.etree.ElementTree as ET
        env = ('<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"'
               ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns="urn:vim25"><soapenv:Body>'
               f'{body}</soapenv:Body></soapenv:Envelope>')
        headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": "urn:vim25/7.0", "User-Agent": "dba-radar"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        status, rh, raw = self.http(f"https://{self.host}/sdk", env.encode(), headers)
        for k, v in rh.items():
            if k.lower() == "set-cookie" and "vmware_soap_session" in v:
                self.cookie = v.split(";", 1)[0]
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            raise VCenterError(f"vCenter SOAP 응답을 읽을 수 없음 (HTTP {status})") from None
        body_el = _child(root, "Body")
        if body_el is None or not len(body_el):
            raise VCenterError(f"vCenter SOAP 응답이 비어 있음 (HTTP {status})")
        resp = body_el[0]
        if _local(resp.tag) == "Fault":
            fs = _child(resp, "faultstring")
            raise VCenterError(f"vCenter: {(fs.text if fs is not None else '') or 'SOAP fault'} (HTTP {status})")
        return resp

    def vm_stats(self) -> dict:
        """{moref: {power, cpu_mhz, cpu_max_mhz, mem_mb, mem_total_mb, disks: [{path, capacity, free}]}}"""
        if not self.user or not self.password:
            raise VCenterError("vCenter 계정이 없습니다 (username 설정 + 환경변수 password_env)")
        sc = _child(self.call('<RetrieveServiceContent><_this type="ServiceInstance">ServiceInstance</_this>'
                              '</RetrieveServiceContent>'), "returnval")

        def ref(name):
            el = _child(sc, name)
            return el.get("type"), el.text

        pc, sm, vm_mgr, root = ref("propertyCollector"), ref("sessionManager"), ref("viewManager"), ref("rootFolder")
        self.call(f'<Login><_this type="{sm[0]}">{sm[1]}</_this><userName>{_xml_escape(self.user)}</userName>'
                  f'<password>{_xml_escape(self.password)}</password></Login>')
        try:
            view = _child(self.call(f'<CreateContainerView><_this type="{vm_mgr[0]}">{vm_mgr[1]}</_this>'
                                    f'<container type="{root[0]}">{root[1]}</container><type>VirtualMachine</type>'
                                    '<recursive>true</recursive></CreateContainerView>'), "returnval").text
            paths = "".join(f"<pathSet>{p}</pathSet>" for p in VIM_PROPS)
            resp = self.call(f'<RetrievePropertiesEx><_this type="{pc[0]}">{pc[1]}</_this><specSet>'
                             f'<propSet><type>VirtualMachine</type>{paths}</propSet>'
                             f'<objectSet><obj type="ContainerView">{view}</obj><skip>true</skip>'
                             '<selectSet xsi:type="TraversalSpec"><name>v</name><type>ContainerView</type><path>view</path>'
                             '<skip>false</skip></selectSet></objectSet></specSet><options><maxObjects>500</maxObjects></options>'
                             '</RetrievePropertiesEx>')
            out: dict = {}
            for _ in range(200):
                rv = _child(resp, "returnval")
                if rv is None:
                    break
                for obj in _children(rv, "objects"):
                    out[_child(obj, "obj").text] = self._parse(obj)
                token = _child(rv, "token")
                if token is None:
                    break
                resp = self.call(f'<ContinueRetrievePropertiesEx><_this type="{pc[0]}">{pc[1]}</_this>'
                                 f'<token>{token.text}</token></ContinueRetrievePropertiesEx>')
            return out
        finally:
            try:
                self.call(f'<Logout><_this type="{sm[0]}">{sm[1]}</_this></Logout>')
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _parse(obj) -> dict:
        def num(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return None
        s: dict = {"disks": []}
        for ps in _children(obj, "propSet"):
            name, val = _child(ps, "name").text, _child(ps, "val")
            if val is None:
                continue
            if name == "guest.disk":
                for di in _children(val, "GuestDiskInfo"):
                    p = _child(di, "diskPath")
                    s["disks"].append({"path": (p.text or "") if p is not None else "",
                                       "capacity": num(getattr(_child(di, "capacity"), "text", None)),
                                       "free": num(getattr(_child(di, "freeSpace"), "text", None))})
            else:
                key = {"runtime.powerState": "power", "summary.quickStats.overallCpuUsage": "cpu_mhz",
                       "summary.runtime.maxCpuUsage": "cpu_max_mhz", "summary.quickStats.guestMemoryUsage": "mem_mb",
                       "summary.config.memorySizeMB": "mem_total_mb"}.get(name)
                if key:
                    s[key] = val.text if key == "power" else num(val.text)
        return s
