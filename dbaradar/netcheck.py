"""접속 검사: 여러 '검사 위치'(인터넷 PC, 폐쇄망 VDI, AWS EC2 모니터링 서버 등) → 각 DB.

검사 위치마다 결과를 얻는 방법(mode)이 다르다.
- local : DBA Radar 가 실행 중인 이 서버에서 직접 TCP 연결 시험
- agent : 그 위치에서 에이전트 스크립트(tools/netcheck_agent.*)를 돌려 만든 결과를 업로드
- rule  : 실측 없이 보안그룹·경로 규칙만으로 예상 판정

실측 결과(raw)와 보안그룹 분석·위치별 경로 규칙을 합쳐 '무엇을 열어야 하는지' 판정한다.
위치 유형(type)에 따라 판정 기준이 다르다.
- vdi      : 사내망 → 사내 방화벽 → VPN/전용선 → AWS. 접속돼야 정상.
- ec2      : AWS VPC 안. 같은 VPC 는 보안그룹만, 다른 VPC 는 피어링/TGW 라우팅도 필요. 접속돼야 정상.
- internet : 인터넷. 접속되면 '노출 위험', 막혀 있으면 정상.
"""
from __future__ import annotations

import fnmatch
import ipaddress
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

DEFAULT_PORTS = [("mysql", 3306), ("maria", 3306), ("aurora-mysql", 3306), ("postgres", 5432), ("mongo", 27017),
                 ("docdb", 27017), ("oracle", 1521), ("sqlserver", 1433),
                 ("mssql", 1433), ("neptune", 8182)]

LOC_TYPES = {"vdi": "폐쇄망 VDI", "ec2": "AWS EC2", "ecs": "알리바바 ECS", "internet": "인터넷 PC"}
MODES = {"local": "이 서버에서 직접 검사", "agent": "에이전트 결과 업로드", "rule": "규칙 분석만 (실측 없음)"}

VERDICTS = {
    "ok": ("접속 가능", "ok"),
    "blocked": ("차단됨 (정상)", "ok"),
    "pred_ok": ("규칙상 허용 (실측 전)", "ok"),
    "exposed": ("인터넷에서 접속 가능 (노출)", "bad"),
    "internal": ("사내망 경로로 접속됨 (망분리 확인)", "warn"),
    "sg": ("보안그룹 오픈 필요", "bad"),
    "fw": ("방화벽 / 네트워크 경로 확인 필요", "bad"),
    "fw_sg?": ("보안그룹(접두사 목록) + 경로 확인 필요", "bad"),
    "route": ("경로 없음 (라우팅·VPN 확인)", "bad"),
    "path": ("경로 확인 필요 (실측 전)", "warn"),
    "refused": ("포트 닫힘 (DB 리스너·포트 확인)", "warn"),
    "dns": ("DNS 조회 실패", "warn"),
    "skip": ("검사 안 함", "muted"),
}
# 조치가 필요한 판정 (요청 목록·대시보드에 모음)
TODO = ("exposed", "internal", "sg", "fw", "fw_sg?", "route", "dns")
# 인터넷 위치의 출구 공인 IP 를 모를 때: 전 세계 허용(0.0.0.0/0) 규칙만 걸리도록 임의의 공인 IP 로 평가
ANYWHERE = ipaddress.ip_network("198.51.100.1/32")


# --------------------------------------------------------------------------- 검사 위치

def local_source_ips() -> list[str]:
    """이 서버가 사설망으로 나갈 때 쓰는 IP (패킷을 보내지 않고 라우팅 테이블로만 판단)."""
    ips = []
    for probe in ("10.255.255.255", "172.31.255.255", "192.168.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((probe, 1))
            ips.append(s.getsockname()[0])
            s.close()
        except OSError:
            pass
    return sorted(set(ips))


def locations(settings: dict) -> list[dict]:
    """설정의 network.locations. 없으면 '이 서버' 하나 (예전 설정 network.source_cidrs 호환)."""
    conf = settings.get("network") or {}
    raw = conf.get("locations") or [{"id": "local", "name": socket.gethostname(), "type": conf.get("location_type", "vdi"),
                                     "mode": "local", "source_cidrs": conf.get("source_cidrs") or []}]
    out, has_local = [], False
    for i, l in enumerate(raw):
        mode = l.get("mode") or "rule"
        if mode == "local":
            if has_local:  # 직접 검사는 DBA Radar 가 도는 한 곳만
                mode = "agent"
            has_local = True
        typ = l.get("type") or "vdi"
        out.append({"id": str(l.get("id") or f"loc{i + 1}"), "name": l.get("name") or l.get("id") or f"위치 {i + 1}",
                    "type": typ if typ in LOC_TYPES else "vdi", "type_text": LOC_TYPES.get(typ, typ), "mode": mode,
                    "mode_text": MODES.get(mode, mode), "source_cidrs": [str(c) for c in l.get("source_cidrs") or []],
                    "account": l.get("account"), "region": l.get("region"), "instance_id": l.get("instance_id"),
                    "private_ip": l.get("private_ip"), "vpc_id": l.get("vpc_id"),
                    "security_groups": list(l.get("security_groups") or []), "note": l.get("note", "")})
    return out


def resolve_ec2(loc: dict, acct) -> dict:
    """EC2 위치: instance_id 로 Private IP · VPC · 보안그룹을 채운다 (설정값이 있으면 그대로)."""
    if loc["type"] != "ec2" or not loc.get("instance_id") or acct is None or not loc.get("region"):
        return {}
    r = acct.client("ec2", loc["region"]).describe_instances(InstanceIds=[loc["instance_id"]])
    inst = next((i for x in r.get("Reservations", []) for i in x.get("Instances", [])), None)
    if not inst:
        return {}
    return {"private_ip": inst.get("PrivateIpAddress"), "vpc_id": inst.get("VpcId"),
            "security_groups": [g["GroupId"] for g in inst.get("SecurityGroups", [])],
            "instance_name": next((t["Value"] for t in inst.get("Tags", []) if t["Key"] == "Name"), "")}


def resolve_ecs(loc: dict, acct) -> dict:
    """알리바바 ECS 위치: instance_id 로 Private IP · VPC · 보안그룹을 채운다."""
    if loc["type"] != "ecs" or not loc.get("instance_id") or acct is None or not loc.get("region"):
        return {}
    r = acct.call("ecs", loc["region"], "DescribeInstances", {"InstanceIds": [loc["instance_id"]]})
    inst = next(iter(((r.get("Instances") or {}).get("Instance") or [])), None)
    if not inst:
        return {}
    vpc = inst.get("VpcAttributes") or {}
    ips = ((vpc.get("PrivateIpAddress") or {}).get("IpAddress") or [None])
    return {"private_ip": ips[0], "vpc_id": vpc.get("VpcId"),
            "security_groups": (inst.get("SecurityGroupIds") or {}).get("SecurityGroupId") or [],
            "instance_name": inst.get("InstanceName", "")}


def loc_sources(loc: dict, measured_ips: list[str] | None = None) -> tuple[list, str]:
    """보안그룹 판정에 쓸 출발지 대역과 그 근거."""
    if loc["source_cidrs"]:
        return [ipaddress.ip_network(c, strict=False) for c in loc["source_cidrs"]], "설정 (source_cidrs)"
    if loc["type"] in ("ec2", "ecs") and loc.get("private_ip"):
        return [ipaddress.ip_network(f'{loc["private_ip"]}/32')], ("EC2" if loc["type"] == "ec2" else "ECS") + " Private IP"
    if loc["type"] == "internet":
        return [ANYWHERE], "출구 공인 IP 미설정 — 0.0.0.0/0 규칙만 판정"
    if loc["mode"] == "local":
        return [ipaddress.ip_network(f"{ip}/32") for ip in local_source_ips()], "자동 감지 (이 서버의 IP)"
    if measured_ips:
        return [ipaddress.ip_network(f"{ip}/32") for ip in measured_ips], "에이전트가 보고한 IP"
    return [], "미설정"


# --------------------------------------------------------------------------- 대상

def guess_port(d: dict) -> int | None:
    p = str(d.get("port") or "").strip()
    if p.isdigit():
        return int(p)
    eng = (d.get("engine") or "").lower() + " " + (d.get("name") or "").lower()
    return next((port for k, port in DEFAULT_PORTS if k in eng), None)


DB_PORTS = (3306, 5432, 1433, 1521, 27017, 8182, 9042, 9200, 5439)


def port_from_sgs(sg_index: dict, d: dict) -> int | None:
    """보안그룹 인바운드에 열린 잘 알려진 DB 포트 중 가장 많이 나온 것."""
    seen: dict[int, int] = {}
    for s in d.get("security_groups") or []:
        sg = sg_index.get((d["account"], d["region"], s.split(" ")[0]))
        for r in (sg or {}).get("rules", []):
            if r["proto"] != "tcp":
                continue
            for p in DB_PORTS:
                if r["from"] <= p <= r["to"] and r["to"] - r["from"] < 100:
                    seen[p] = seen.get(p, 0) + 1
    return max(seen, key=seen.get) if seen else None


# EC2 원격 접속(SSH) 포트: 운영/개발 × Linux/Windows (network.ssh 로 변경 가능)
SSH_DEFAULT = {"enabled": True, "ports": {"dev": {"linux": 18181, "windows": 18181},
                                          "prod": {"linux": 18231, "windows": 18230}},
               "dev_accounts": [], "dev_name_patterns": ["*dev*"], "env_tag": ""}


def ssh_conf(settings: dict | None) -> dict:
    conf = {**SSH_DEFAULT, **(((settings or {}).get("network") or {}).get("ssh") or {})}
    ports = {e: {**SSH_DEFAULT["ports"][e], **((conf.get("ports") or {}).get(e) or {})} for e in ("dev", "prod")}
    return {**conf, "ports": ports}


def ec2_os(d: dict) -> str:
    raw = d.get("raw") or {}
    tags = {k.lower(): str(v).lower() for k, v in (d.get("tags") or {}).items()}
    if raw.get("Platform") == "windows" or "windows" in str(raw.get("PlatformDetails", "")).lower() \
            or "windows" in tags.get("os", ""):
        return "windows"
    return "linux"


def ec2_env(d: dict, conf: dict) -> tuple[str, str]:
    """(dev | prod, 판단 근거)"""
    tag = conf.get("env_tag")
    if tag and (d.get("tags") or {}).get(tag):
        v = str(d["tags"][tag]).lower()
        return ("prod" if v.startswith(("prod", "live", "운영", "prd")) else "dev"), f"태그 {tag}={d['tags'][tag]}"
    if any(fnmatch.fnmatch(d["account"].lower(), str(p).lower()) for p in conf.get("dev_accounts") or []):
        return "dev", f"개발 계정 ({d['account']})"
    name = str(d.get("name") or d.get("label") or "").lower()
    pat = next((p for p in conf.get("dev_name_patterns") or [] if fnmatch.fnmatch(name, str(p).lower())), None)
    if pat:
        return "dev", f"이름 패턴 {pat}"
    return "prod", "기본값 (개발 조건에 해당 없음)"


def ssh_target(d: dict, conf: dict) -> dict:
    os_, (env, why) = ec2_os(d), ec2_env(d, conf)
    return {"os": os_, "env": env, "port": int(conf["ports"][env][os_]),
            "port_src": f'{"운영" if env == "prod" else "개발"} {"Windows" if os_ == "windows" else "Linux"} SSH ({why})'}


def targets(dbs: list[dict], sg_index: dict | None = None, settings: dict | None = None) -> list[dict]:
    sconf = ssh_conf(settings)
    # 클러스터 엔드포인트의 퍼블릭 여부: 멤버 인스턴스 중 하나라도 퍼블릭이면 퍼블릭
    pub_cluster = {(d["account"], d["region"], d["cluster_id"]) for d in dbs
                   if d.get("cluster_id") and d["role"] == "instance" and d.get("public")}
    out = []
    for d in dbs:
        port = guess_port(d)
        port_src = "DB 설정" if d["kind"] not in ("EC2", "VM", "ECS") else ("태그" if str(d.get("port") or "").isdigit() else "엔진 추정")
        if not port and sg_index is not None:
            port, port_src = port_from_sgs(sg_index, d), "보안그룹 추정"
        public = bool(d.get("public")) or (d["role"] == "cluster" and (d["account"], d["region"], d["id"]) in pub_cluster)
        base = {"key": d["key"], "label": d["label"], "account": d["account"], "region": d["region"],
                "kind": d["kind"], "role": d["role"], "status": d.get("status"), "port": port, "port_src": port_src,
                "sgs": [s.split(" ")[0] for s in d.get("security_groups") or []], "vpc_id": d.get("vpc_id"),
                "cluster_id": d.get("cluster_id"), "public": public, "cloud": d.get("cloud", "aws")}
        base["svc"] = "db"
        if d["kind"] in ("EC2", "VM", "ECS"):
            host = d.get("private_ip") or (d.get("endpoint") if d["kind"] == "VM" else None)
            if host:
                out.append({**base, "what": "IP" if d["kind"] == "VM" else "Private IP", "host": host})
                if d["kind"] == "EC2" and sconf.get("enabled", True):
                    st = ssh_target(d, sconf)
                    out.append({**base, "svc": "ssh", "what": "SSH", "host": host, "port": st["port"],
                                "port_src": st["port_src"], "os": st["os"], "env": st["env"]})
            continue
        if d.get("endpoint"):
            out.append({**base, "what": "클러스터(쓰기)" if d["role"] == "cluster" else "인스턴스", "host": d["endpoint"]})
        if d.get("reader_endpoint"):
            out.append({**base, "what": "클러스터(읽기)", "host": d["reader_endpoint"]})
    return out


def skip_reason(t: dict) -> str | None:
    if not t["port"]:
        return "포트를 알 수 없음 (태그 또는 엔진으로 추정 불가)"
    if str(t["status"]).lower() in ("stopped", "stopping", "deleting", "creating"):
        return f'DB 상태 {t["status"]}'
    return None


def agent_targets(tg: list[dict]) -> list[dict]:
    """에이전트에 넘길 최소 정보 (계정·보안그룹 등은 넘기지 않음)."""
    return [{"key": t["key"], "host": t["host"], "port": t["port"]} for t in tg if not skip_reason(t)]


# --------------------------------------------------------------------------- 실측

def tcp_check(host: str, port: int, timeout: float) -> dict:
    try:
        ip = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except OSError as e:
        return {"status": "dns", "ip": None, "ms": None, "error": str(e)}
    t1 = time.perf_counter()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            pass
        return {"status": "ok", "ip": ip, "ms": round((time.perf_counter() - t1) * 1000, 1), "error": ""}
    except ConnectionRefusedError as e:
        return {"status": "refused", "ip": ip, "ms": round((time.perf_counter() - t1) * 1000, 1), "error": str(e)}
    except (socket.timeout, TimeoutError):
        return {"status": "timeout", "ip": ip, "ms": None, "error": f"{timeout:g}초 내 응답 없음"}
    except OSError as e:  # Network is unreachable, No route to host 등
        return {"status": "route", "ip": ip, "ms": None, "error": str(e)}


def measure(tg: list[dict], settings: dict) -> dict:
    """이 서버에서 직접 TCP 연결 시험. 결과는 에이전트 업로드와 같은 형식."""
    conf = settings.get("network") or {}
    timeout = float(conf.get("timeout_seconds", 3))
    todo = agent_targets(tg)

    def one(t):
        return {**t, **tcp_check(t["host"], t["port"], timeout)}
    with ThreadPoolExecutor(max_workers=int(conf.get("workers", 64))) as ex:
        results = list(ex.map(one, todo))
    return {"results": results, "at": datetime.now(timezone.utc), "hostname": socket.gethostname(),
            "local_ips": local_source_ips(), "timeout": timeout, "via": "local"}


def normalize_upload(data: dict) -> dict:
    """에이전트 결과 JSON 검증·정리."""
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise ValueError("results 목록이 없습니다")
    ok_status = {"ok", "refused", "timeout", "route", "dns"}
    rows = []
    for r in data["results"][:20000]:
        if not isinstance(r, dict) or r.get("status") not in ok_status:
            continue
        try:
            port = int(r.get("port"))
        except (TypeError, ValueError):
            continue
        ms = r.get("ms")
        rows.append({"key": str(r.get("key", ""))[:300], "host": str(r.get("host", ""))[:300], "port": port,
                     "status": r["status"], "ip": (str(r["ip"])[:64] if r.get("ip") else None),
                     "ms": float(ms) if isinstance(ms, (int, float)) else None, "error": str(r.get("error") or "")[:300]})
    at = data.get("at")
    try:
        at = datetime.fromisoformat(str(at).replace("Z", "+00:00")) if at else datetime.now(timezone.utc)
    except ValueError:
        at = datetime.now(timezone.utc)
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    ips = [str(x)[:64] for x in (data.get("local_ips") or []) if isinstance(x, str)][:16]
    return {"results": rows, "at": at, "hostname": str(data.get("hostname") or "")[:100], "local_ips": ips,
            "timeout": data.get("timeout"), "via": "agent", "location": str(data.get("location") or "")}


# --------------------------------------------------------------------------- 판정

def sg_allows(sg_index: dict, account: str, region: str, sg_ids: list[str], port: int, sources: list,
              src_sgs: list[str] | None = None) -> dict:
    """보안그룹 인바운드 규칙 평가. result: yes / no / unknown(접두사 목록 등 판단 불가) / nodata"""
    matched, unknown, seen = [], [], 0
    src_sgs = set(src_sgs or [])
    for sid in sg_ids:
        sg = sg_index.get((account, region, sid))
        if not sg:
            continue
        seen += 1
        for r in sg["rules"]:
            if r["proto"] not in ("tcp", "-1"):
                continue
            if r["proto"] == "tcp" and not (r["from"] <= port <= r["to"]):
                continue
            for c in r["cidrs"]:
                net = ipaddress.ip_network(c, strict=False)
                if any(s.version == net.version and s.subnet_of(net) for s in sources):
                    desc = (r.get("cidr_desc") or {}).get(c, "")
                    matched.append(f'{sid} ({sg["name"]}): {c} {r["port_text"]}' + (f' ({desc})' if desc else ""))
            for ref in r.get("sg_refs") or []:
                if ref and ref.split("/")[-1] in src_sgs:
                    matched.append(f'{sid} ({sg["name"]}): 보안그룹 {ref} {r["port_text"]}')
            for pl in r["prefix_lists"]:
                unknown.append(f"{sid}: 접두사 목록 {pl} {r['port_text']}")
    if not seen:
        return {"result": "nodata", "matched": [], "unknown": []}
    return {"result": "yes" if matched else ("unknown" if unknown else "no"), "matched": matched, "unknown": unknown}


def path_of(loc: dict, t: dict) -> tuple[str, str]:
    """위치 → 대상의 네트워크 경로. (ok | check | none, 설명)"""
    typ = loc["type"]
    if typ == "ecs":  # 알리바바 ECS 에서 검사
        if t.get("cloud") == "ali":
            if loc.get("vpc_id") and t.get("vpc_id") == loc["vpc_id"]:
                return "ok", "같은 VPC"
            if t["region"] == loc.get("region"):
                return "check", "다른 VPC — CEN/VPC 피어링 라우팅"
            return "check", "다른 리전 — CEN 리전 간 연결"
        if t["kind"] == "VM":
            return "check", "알리바바 → VPN/전용선 → 사내 방화벽"
        return "check", "알리바바 → AWS (인터넷·VPN·전용선)"
    if t.get("cloud") == "ali":
        if typ == "internet":
            return ("ok", "퍼블릭 연결 주소") if t.get("public") else ("none", "알리바바 사설 주소")
        if typ == "ec2":
            return "check", "AWS → 알리바바 클라우드 (인터넷·VPN·전용선)"
        return "check", "사내 방화벽 → VPN/전용선 → 알리바바 클라우드"
    if typ == "internet":
        if t["kind"] == "VM":
            return "none", "사내망 전용"
        return ("ok", "퍼블릭 엔드포인트") if t.get("public") else ("none", "사설 엔드포인트")
    if typ == "ec2":
        if t["kind"] == "VM":
            return "check", "AWS → DX/VPN → 사내 방화벽"
        if loc.get("vpc_id") and t.get("vpc_id") == loc["vpc_id"]:
            return "ok", "같은 VPC"
        if t["region"] == loc.get("region"):
            return "check", "다른 VPC — 피어링/TGW 라우팅"
        return "check", "다른 리전 — 리전 간 피어링/TGW"
    if t["kind"] == "VM":
        return "check", "사내망 → 사내 방화벽"
    return "check", "사내 방화벽 → VPN/전용선 → AWS"


def evaluate(loc: dict, tg: list[dict], raw: dict | None, sg_index: dict) -> dict:
    """위치 하나의 판정 결과. raw 는 실측 결과(없으면 규칙 분석)."""
    measured = {(r["key"], r["host"], r["port"]): r for r in (raw or {}).get("results", [])}
    by_host = {(r["host"], r["port"]): r for r in (raw or {}).get("results", [])}
    sources, src_from = loc_sources(loc, (raw or {}).get("local_ips"))
    src_sgs = loc["security_groups"] if loc["type"] in ("ec2", "ecs") else []
    rows = []
    for t in tg:
        r = {**t, "loc": loc["id"], "status": None, "ip": None, "ms": None, "error": ""}
        sk = skip_reason(t)
        m = None if sk else (measured.get((t["key"], t["host"], t["port"])) or by_host.get((t["host"], t["port"])))
        if sk:
            r.update(status="skip", error=sk)
        elif m:
            r.update(status=m["status"], ip=m.get("ip"), ms=m.get("ms"), error=m.get("error") or "")
        r["measured"] = bool(m)
        r["sg"] = sg_allows(sg_index, t["account"], t["region"], t["sgs"], t["port"], sources, src_sgs) \
            if t["port"] and t["kind"] != "VM" else {"result": "nodata", "matched": [], "unknown": []}
        r["path"], r["path_text"] = path_of(loc, t)
        r["ip_private"] = bool(r.get("ip")) and ipaddress.ip_address(r["ip"]).is_private
        r["verdict"] = _verdict(loc, r, bool(sources or src_sgs))
        r["verdict_text"], r["verdict_cls"] = VERDICTS[r["verdict"]]
        r["action"] = action_text(r, loc, sources)
        rows.append(r)
    counts: dict = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return {"loc": loc, "raw": raw, "rows": rows, "counts": counts, "sources": [str(s) for s in sources if s != ANYWHERE],
            "source_from": src_from, "todo": [r for r in rows if r["verdict"] in TODO],
            "measured": sum(1 for r in rows if r["measured"])}


def _verdict(loc: dict, r: dict, src_known: bool = True) -> str:
    st, sg, path = r["status"], r["sg"]["result"], r["path"]
    if st == "skip":
        return "skip"
    if loc["type"] == "internet":
        if st:  # 실측: 퍼블릭 엔드포인트로 접속되면 노출, 사설 주소로 접속되면 사내망(VPN/전용선) 경로
            if st != "ok":
                return "blocked"
            return "exposed" if r.get("public") else "internal"
        return "exposed" if path == "ok" and sg == "yes" else "blocked"
    if st == "ok":
        return "ok"
    if st == "timeout":
        return "sg" if sg == "no" else ("fw_sg?" if sg == "unknown" else "fw")
    if st:
        return st  # refused / dns / route
    # 규칙 분석 (실측 없음). 출발지를 모르면 보안그룹을 판단할 수 없음
    if not src_known:
        return "path"
    if sg == "no":
        return "sg"
    if sg in ("yes", "nodata") and path == "ok" and r["kind"] != "VM":
        return "pred_ok" if sg == "yes" else "path"
    return "path"


def action_text(r: dict, loc: dict, sources: list) -> str:
    src = ", ".join(str(s) for s in sources if s != ANYWHERE) or f'({loc["name"]} 출발지 IP)'
    dst = f'{r.get("ip") or r["host"]}:{r["port"]}'
    v, typ = r["verdict"], loc["type"]
    sg = r["sgs"][0] if r["sgs"] else "(보안그룹)"
    if v == "internal":
        return (f"퍼블릭 엔드포인트가 아닌 사설 주소({dst})로 접속됨 — 인터넷 PC 망에서 AWS 사설 대역으로 가는 "
                "경로(VPN/전용선)가 열려 있음. 망분리 정책상 의도된 것인지 확인하고 아니면 사내 방화벽에서 차단")
    if r.get("cloud") == "ali":
        wl = sg.startswith("wl:")
        if v == "exposed":
            return "인터넷 노출 — 퍼블릭 연결 주소 해제 또는 " + ("IP 화이트리스트" if wl else f"보안그룹 {sg}") + " 에서 0.0.0.0/0·공인 대역 제거"
        if v == "sg":
            return ("알리바바 IP 화이트리스트에" if wl else f"알리바바 보안그룹 {sg} 인바운드에") + f" 출발지 {src} 추가 (TCP {r['port']})"
    if v == "exposed":
        return ("인터넷 노출 — 퍼블릭 액세스(PubliclyAccessible) 해제 또는 보안그룹 "
                f"{sg} 에서 0.0.0.0/0·공인 대역 인바운드 제거")
    if typ == "ec2":
        if v == "sg":
            ref = f'보안그룹 {", ".join(loc["security_groups"])} (참조 권장)' if loc["security_groups"] and r["path"] == "ok" else src
            return f"AWS 보안그룹 {sg} 인바운드 TCP {r['port']} 허용 — 소스 {ref}"
        if v in ("fw", "fw_sg?", "route"):
            if r["kind"] == "VM":
                return f"DX/VPN 경로 및 사내 방화벽에서 {src} → {dst} (TCP) 허용"
            return f"{r['path_text']} 확인 — 라우팅 테이블·NACL 에서 {src} → {dst} (TCP) 허용"
        if v == "dns":
            return f"VPC DNS 에서 {r['host']} 해석 확인 (프라이빗 호스팅 영역 VPC 연결, Resolver 규칙)"
        if v == "path" and not sources and not loc["security_groups"]:
            return "출발지 미설정 — instance_id(또는 private_ip·security_groups)를 지정하거나 에이전트 결과를 올리면 판정"
        if v == "path":
            return f"실측 필요 — {r['path_text']}"
    if v == "sg":
        return f"AWS 보안그룹 {sg} 인바운드 TCP {r['port']} 허용 — 소스 {src}"
    if v in ("fw", "fw_sg?") and r["kind"] == "VM":
        return f"사내 방화벽에서 {src} → {dst} (TCP) 허용"
    if v in ("fw", "fw_sg?"):
        return f"사내 방화벽에서 {src} → {dst} (TCP) 허용 및 VPN/전용선 라우팅 확인"
    if v == "route":
        return f"{src} 에서 {r.get('ip')} 대역으로 가는 경로(VPN/전용선/TGW) 확인"
    if v == "dns":
        return f"사내 DNS 에서 {r['host']} 해석 가능하도록 설정 (Route 53 Resolver 조건부 전달 등)"
    if v == "refused":
        if r.get("svc") == "ssh":
            return f"네트워크는 열려 있음 — 서버의 SSH 서비스가 {r['port']} 포트로 떠 있는지 확인 (sshd Port 설정)"
        return "네트워크는 열려 있음 — DB 포트와 리스너(바인드 주소) 확인"
    if v == "path":
        if not sources:
            return f"출발지 미설정 — source_cidrs{' 또는 instance_id' if typ == 'ec2' else ''} 를 지정하거나 에이전트 결과를 올리면 판정"
        return f"실측 필요 — {r['path_text']} (에이전트 결과를 올리면 확정)"
    return ""


# --------------------------------------------------------------------------- 위치별 비교 (접속 유무)

REACH = {"ok": "yes", "exposed": "yes", "internal": "yes", "pred_ok": "yes", "sg": "no", "fw": "no", "fw_sg?": "no", "route": "no",
         "dns": "no", "refused": "no", "blocked": "no", "path": "unk", "skip": "skip"}


def reach_cell(loc: dict, rows: list[dict]) -> dict:
    """한 DB 의 여러 엔드포인트(쓰기/읽기 등)를 묶어 위치 한 곳의 접속 유무로 요약."""
    st = [REACH[r["verdict"]] for r in rows if REACH[r["verdict"]] != "skip"]
    if not st:
        reach = "skip"
    elif all(x == "yes" for x in st):
        reach = "yes"
    elif all(x == "no" for x in st):
        reach = "no"
    elif "yes" in st:
        reach = "partial"
    else:
        reach = "unk" if all(x == "unk" for x in st) else ("no" if "no" in st and "yes" not in st else "unk")
    measured = any(r["measured"] for r in rows)
    internet = loc["type"] == "internet"
    todo = any(r["verdict"] in TODO for r in rows)
    label = {"yes": "접속", "no": "차단" if internet else "불가", "partial": "일부", "unk": "미확인", "skip": "-"}[reach]
    only_internal = internet and reach == "yes" and all(r["verdict"] == "internal" for r in rows if r["verdict"] != "skip")
    if only_internal:
        label = "접속(사내망)"
    good = (reach == "no") if internet else (reach == "yes")
    cls = "muted" if reach in ("skip", "unk") else ("ok" if good else ("bad" if todo or reach == "yes" else "warn"))
    if only_internal:
        cls = "warn"
    icon = {"yes": "●", "no": "○" if internet else "✕", "partial": "◐", "unk": "?", "skip": ""}[reach]
    worst = next((r for r in rows if r["verdict"] in TODO), None) or rows[0]
    ms = [r["ms"] for r in rows if r.get("ms")]
    tip = "\n".join(f'{r["what"]} {r["host"]}:{r["port"]} — {r["verdict_text"]}' + (f' ({r["action"]})' if r["action"] else "")
                    for r in rows)
    return {"reach": reach, "label": label, "icon": icon, "cls": cls, "measured": measured, "todo": todo,
            "detail": worst["verdict_text"] if (todo or reach in ("unk", "partial")) else "",
            "ms": min(ms) if ms else None, "title": tip}
