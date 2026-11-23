#!/usr/bin/env python3
"""DBA Radar 접속 검사 에이전트 (Python 3.6+, 표준 라이브러리만 사용).

검사 위치(예: AWS EC2 모니터링 서버)에서 각 DB 로 TCP 연결만 시험하고 결과를 JSON 으로 남긴다.
DB 에 로그인하지 않으며, 연결이 맺어지면 바로 끊는다.

파일로 주고받기 (폐쇄망 등 서버에 직접 접속할 수 없을 때):
    python3 netcheck_agent.py --targets netcheck-targets-mon.json --out netcheck-result-mon.json
    → 만들어진 결과 파일을 DBA Radar [접속 검사] 화면에서 업로드

서버로 바로 올리기 (이 위치에서 DBA Radar 에 접속할 수 있을 때):
    export DBARADAR_AGENT_TOKEN=...   # 서버와 같은 값
    python3 netcheck_agent.py --server http://dbaradar.example:8080 --location mon
"""
import argparse
import json
import os
import socket
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


def local_ips():
    ips = set()
    for probe in ("10.255.255.255", "172.31.255.255", "192.168.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect((probe, 1))
            ips.add(s.getsockname()[0])
            s.close()
        except OSError:
            pass
    return sorted(ips)


def check(t, timeout):
    host, port = t["host"], int(t["port"])
    out = {"key": t.get("key", ""), "host": host, "port": port}
    try:
        ip = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except OSError as e:
        out.update(status="dns", ip=None, ms=None, error=str(e))
        return out
    t1 = time.perf_counter()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            pass
        out.update(status="ok", ip=ip, ms=round((time.perf_counter() - t1) * 1000, 1), error="")
    except ConnectionRefusedError as e:
        out.update(status="refused", ip=ip, ms=round((time.perf_counter() - t1) * 1000, 1), error=str(e))
    except (socket.timeout, TimeoutError):
        out.update(status="timeout", ip=ip, ms=None, error="%g초 내 응답 없음" % timeout)
    except OSError as e:
        out.update(status="route", ip=ip, ms=None, error=str(e))
    return out


def http(method, url, token, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-DBARadar-Token": token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser(description="DBA Radar 접속 검사 에이전트")
    ap.add_argument("--targets", help="대상 목록 JSON (화면에서 내려받은 netcheck-targets-*.json)")
    ap.add_argument("--out", help="결과 JSON 저장 경로")
    ap.add_argument("--server", help="DBA Radar 주소 (예: http://host:8080) — 대상 받기·결과 올리기를 바로 함")
    ap.add_argument("--location", help="검사 위치 id (config.yaml 의 network.locations[].id)")
    ap.add_argument("--timeout", type=float, help="TCP 연결 대기 초 (기본: 대상 목록의 값 또는 3)")
    ap.add_argument("--workers", type=int, default=32)
    a = ap.parse_args()
    token = os.environ.get("DBARADAR_AGENT_TOKEN", "")
    if a.server and not token:
        sys.exit("--server 를 쓰려면 환경변수 DBARADAR_AGENT_TOKEN 이 필요합니다.")

    if a.targets:
        with open(a.targets, encoding="utf-8-sig") as f:
            spec = json.load(f)
    elif a.server:
        spec = http("GET", a.server.rstrip("/") + "/api/netcheck/targets?loc=" + (a.location or ""), token)
    else:
        sys.exit("--targets 또는 --server 중 하나가 필요합니다.")
    location = a.location or spec.get("location") or ""
    timeout = a.timeout or float(spec.get("timeout") or 3)
    targets = spec.get("targets") or []
    print("대상 %d개, 연결 대기 %g초 ..." % (len(targets), timeout), file=sys.stderr)
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        results = list(ex.map(lambda t: check(t, timeout), targets))
    res = {"location": location, "hostname": socket.gethostname(), "local_ips": local_ips(),
           "at": datetime.now(timezone.utc).isoformat(), "timeout": timeout, "agent": "python", "results": results}
    summary = {}
    for r in results:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    print("결과: " + ", ".join("%s %d" % kv for kv in sorted(summary.items())), file=sys.stderr)

    if a.out or not a.server:
        path = a.out or "netcheck-result-%s.json" % (location or "agent")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
        print("저장: " + path, file=sys.stderr)
    if a.server:
        r = http("POST", a.server.rstrip("/") + "/api/netcheck/results?loc=" + location, token, res)
        print("업로드: %s" % r, file=sys.stderr)


if __name__ == "__main__":
    main()
