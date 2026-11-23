"""DB 엔진 버전 · 보안 패치 분석.

- AWS: 현재 버전에서 올라갈 수 있는 버전(마이너/메이저), 버전 상태, 메이저 버전 표준/연장 지원 종료일
- NVD(미국 국가 취약점 DB): 오픈소스 엔진(MySQL·MariaDB·PostgreSQL·MongoDB)의 해당 버전에 영향을 주는 CVE
  NVD 에는 제품명과 버전 문자열(CPE)만 보낸다. 결과는 디스크에 캐시(기본 24시간).
- 판정: 긴급 / 업그레이드 권장 / 최신 / 확인 불가
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"

# 엔진 → NVD CPE 접두사 (AWS 가 자체 패치하는 상용/관리형 엔진은 NVD 로 판단하지 않음)
CPE = {"mysql": "cpe:2.3:a:oracle:mysql", "mariadb": "cpe:2.3:a:mariadb:mariadb",
       "postgres": "cpe:2.3:a:postgresql:postgresql", "mongodb": "cpe:2.3:a:mongodb:mongodb"}

VERDICT = {"urgent": ("긴급", "bad"), "upgrade": ("업그레이드 권장", "warn"), "ok": ("최신", "ok"),
           "unknown": ("확인 불가", "muted")}


def _utc(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def nvd_target(d: dict, aws: dict | None) -> tuple[str | None, str]:
    """DB → (CPE 문자열, 설명). 판단 불가면 (None, 이유)."""
    eng, ver = (d.get("engine") or "").lower(), (d.get("engine_version") or "").strip()
    if d.get("cloud") == "ali" and d["kind"] != "ECS":
        return None, "알리바바 관리형 DB — 마이너 버전 정보가 없어 NVD 분석 제외 (콘솔에서 마이너 버전 확인)"
    if d["kind"] in ("EC2", "VM", "ECS"):
        if not ver:
            return None, ("버전 정보 없음 (vSphere 태그 DBVersion 또는 설정 overrides 필요)" if d["kind"] == "VM"
                          else "버전 정보 없음 (EC2 태그 DBVersion 필요)")
        for k in ("mongo", "postgres", "maria", "mysql"):
            if k in eng:
                key = {"mongo": "mongodb", "maria": "mariadb"}.get(k, k)
                return f"{CPE[key]}:{ver}", ""
        return None, f"엔진 '{eng}' 은 CVE 자동 조회 대상이 아님"
    if eng in ("mysql", "mariadb", "postgres"):
        return f"{CPE[eng]}:{ver}", ""
    if eng == "aurora-postgresql":
        return f"{CPE['postgres']}:{ver}", "Aurora 는 AWS 가 별도 패치 — 호환 PostgreSQL 버전 기준 참고값"
    if eng == "aurora-mysql":
        # 예: "Aurora MySQL 3.10.4 (compatible with MySQL 8.0.42)"
        m = re.search(r"compatible with MySQL (\d+\.\d+\.\d+)", (aws or {}).get("description") or "")
        if m:
            return f"{CPE['mysql']}:{m.group(1)}", f"Aurora 는 AWS 가 별도 패치 — 호환 MySQL {m.group(1)} 기준 참고값"
        return None, "Aurora MySQL 호환 버전을 알 수 없음"
    return None, "상용/관리형 엔진 — AWS 최신 버전 여부로 판단"


class VersionAnalyzer:
    def __init__(self, service, settings: dict, data_dir: str):
        self.svc = service
        conf = settings.get("cve") or {}
        self.enabled = conf.get("enabled", True)
        self.cache_hours = float(conf.get("cache_hours", 24))
        self.api_key = os.environ.get("NVD_API_KEY") or ""
        self.urgent_days = int(conf.get("support_end_warn_days", 180))
        self.aws_ttl = 6 * 3600
        self._aws: dict = {}     # (region, engine, version) → (ts, info)
        self._life: dict = {}    # (region, engine) → (ts, [major versions])
        self._lock = threading.Lock()
        self.cache_path = os.path.join(data_dir, "nvd-cache.json")
        self._nvd = self._load_cache()
        self._queue: list[str] = []
        self._qlock = threading.Lock()
        self.nvd_error = ""
        self.nvd_running = False
        if self.enabled:
            threading.Thread(target=self._nvd_worker, name="nvd", daemon=True).start()

    # ------------------------------------------------------------------ AWS
    def _acct_for(self, snap, region):
        for d in snap["dbs"]:
            if d["region"] == region and d["kind"] not in ("EC2", "VM") and d.get("cloud", "aws") == "aws":
                return self.svc._acct(d["account"])
        return None

    def _aws_info(self, acct, region, engine, version):
        key = (region, engine, version)
        ent = self._aws.get(key)
        if ent and time.time() - ent[0] < self.aws_ttl:
            return ent[1]
        rds = acct.client("rds", region)
        try:
            r = rds.describe_db_engine_versions(Engine=engine, EngineVersion=version)["DBEngineVersions"]
        except Exception as e:  # noqa: BLE001
            info = {"error": f"{type(e).__name__}: {e}"}
        else:
            if not r:
                info = {"error": "AWS 버전 목록에 없음 (지원 종료되었거나 사용자 지정 버전)", "missing": True}
            else:
                v = r[0]
                tg = v.get("ValidUpgradeTarget", [])
                minors = [t["EngineVersion"] for t in tg if not t.get("IsMajorVersionUpgrade")]
                majors = sorted({t["EngineVersion"] for t in tg if t.get("IsMajorVersionUpgrade")})
                info = {"status": v.get("Status"), "description": v.get("DBEngineVersionDescription", ""),
                        "minors": minors, "latest_minor": minors[-1] if minors else None,
                        "majors": majors, "major_families": sorted({_family(engine, m) for m in majors})}
        self._aws[key] = (time.time(), info)
        return info

    def _lifecycle(self, acct, region, engine, version):
        key = (region, engine)
        ent = self._life.get(key)
        if not ent or time.time() - ent[0] > self.aws_ttl:
            try:
                rds = acct.client("rds", region)
                majors = rds.describe_db_major_engine_versions(Engine=engine)["DBMajorEngineVersions"]
            except Exception:  # noqa: BLE001 - 일부 엔진/리전은 미지원
                majors = []
            ent = (time.time(), majors)
            self._life[key] = ent
        best = None
        for m in ent[1]:
            mv = m.get("MajorEngineVersion", "")
            if version == mv or version.startswith(mv + "."):
                if not best or len(mv) > len(best["MajorEngineVersion"]):
                    best = m
        if not best:
            return {}
        out = {"major": best["MajorEngineVersion"]}
        for lc in best.get("SupportedEngineLifecycles", []):
            name = lc.get("LifecycleSupportName", "")
            if "standard" in name:
                out["standard_end"] = _utc(lc.get("LifecycleSupportEndDate"))
            elif "extended" in name:
                out["extended_end"] = _utc(lc.get("LifecycleSupportEndDate"))
        return out

    # ------------------------------------------------------------------ NVD
    def _load_cache(self) -> dict:
        try:
            with open(self.cache_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_cache(self):
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = self.cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._nvd, f, ensure_ascii=False)
        os.replace(tmp, self.cache_path)

    def nvd(self, cpe: str) -> dict | None:
        ent = self._nvd.get(cpe)
        fresh = ent and time.time() - ent.get("ts", 0) < self.cache_hours * 3600
        if not fresh and self.enabled:
            with self._qlock:
                if cpe not in self._queue:
                    self._queue.append(cpe)
        return ent

    def _fetch_nvd(self, cpe: str) -> dict:
        vulns, start = [], 0
        while True:
            q = urllib.parse.urlencode({"virtualMatchString": cpe, "resultsPerPage": 2000, "startIndex": start})
            headers = {"User-Agent": "dba-radar"}
            if self.api_key:
                headers["apiKey"] = self.api_key
            with urllib.request.urlopen(urllib.request.Request(f"{NVD_URL}?{q}", headers=headers), timeout=60) as r:
                j = json.load(r)
            vulns += j.get("vulnerabilities", [])
            start += j.get("resultsPerPage", 0) or 2000
            if start >= j.get("totalResults", 0):
                break
            time.sleep(0.8 if self.api_key else 6.5)
        counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "NONE": 0}
        items = []
        for v in vulns:
            c = v["cve"]
            if c.get("vulnStatus") == "Rejected":
                continue
            m = c.get("metrics", {})
            cv = (m.get("cvssMetricV40") or m.get("cvssMetricV31") or m.get("cvssMetricV30") or [{}])[0].get("cvssData", {})
            sev = (cv.get("baseSeverity") or "NONE").upper()
            counts[sev] = counts.get(sev, 0) + 1
            desc = next((d["value"] for d in c.get("descriptions", []) if d.get("lang") == "en"), "")
            items.append({"id": c["id"], "score": cv.get("baseScore"), "severity": sev, "published": c.get("published", "")[:10],
                          "kev": bool(c.get("cisaExploitAdd")), "desc": desc[:300]})
        items.sort(key=lambda x: (not x["kev"], -(x["score"] or 0), x["published"]), reverse=False)
        return {"ts": time.time(), "total": len(items), "counts": counts, "kev": sum(1 for x in items if x["kev"]),
                "latest": max((x["published"] for x in items), default=""), "top": items[:30]}

    def _nvd_worker(self):
        while True:
            with self._qlock:
                cpe = self._queue.pop(0) if self._queue else None
            if not cpe:
                self.nvd_running = False
                time.sleep(2)
                continue
            self.nvd_running = True
            try:
                self._nvd[cpe] = self._fetch_nvd(cpe)
                self._save_cache()
                self.nvd_error = ""
            except Exception as e:  # noqa: BLE001 - 인터넷 차단 등: 화면에 안내하고 나중에 다시
                self.nvd_error = f"{type(e).__name__}: {e}"
                self._nvd.setdefault(cpe, {"ts": 0, "error": self.nvd_error})
                time.sleep(60)
            time.sleep(0.8 if self.api_key else 6.5)  # NVD 요청 제한 (키 없음: 30초 5회)

    # ------------------------------------------------------------------ 분석
    def analyze(self, snap: dict) -> dict:
        tops = [d for d in snap["dbs"] if d["role"] == "cluster" or not d.get("cluster_id")]
        # AWS 정보 (리전 × 엔진 × 버전 단위, 병렬)
        keys = {(d["region"], d["engine"], d["engine_version"]) for d in tops
                if d["kind"] not in ("EC2", "VM") and d.get("cloud", "aws") == "aws" and d.get("engine") and d.get("engine_version")}
        accts = {r: self._acct_for(snap, r) for r, _, _ in keys}
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {k: ex.submit(lambda k=k: (self._aws_info(accts[k[0]], *k), self._lifecycle(accts[k[0]], *k)))
                    for k in keys if accts.get(k[0])}
            aws = {k: f.result() for k, f in futs.items()}

        now = datetime.now(timezone.utc)
        maint_by_db: dict = {}
        for m in snap.get("maint", []):
            if m.get("db_key"):
                maint_by_db.setdefault(m["db_key"], []).append(m)
        rows = []
        for d in tops:
            info, life = aws.get((d["region"], d["engine"], d["engine_version"]), ({}, {}))
            cpe, note = nvd_target(d, info)
            nv = self.nvd(cpe) if cpe else None
            pend = [m for m in maint_by_db.get(d["key"], []) if m["source"] == "RDS"]
            reasons_u, reasons_w = [], []
            if (d["kind"] in ("EC2", "VM", "ECS") and not d.get("engine_version")) or (d.get("cloud") == "ali" and d["kind"] != "ECS"):
                verdict = "unknown"
            else:
                if info.get("status") == "deprecated" or info.get("missing"):
                    reasons_u.append("AWS 에서 더 이상 제공하지 않는 버전")
                se, ee = life.get("standard_end"), life.get("extended_end")
                if se and se < now:
                    reasons_u.append(f"표준 지원 종료됨 ({se:%Y-%m-%d})" + (" — 연장 지원(추가 요금) 적용 중" if ee and ee > now else ""))
                elif se and (se - now).days < self.urgent_days:
                    reasons_w.append(f"표준 지원 종료 {(se - now).days}일 전 ({se:%Y-%m-%d})")
                if nv and nv.get("kev"):
                    reasons_u.append(f"실제 악용 중인 CVE {nv['kev']}건 (CISA KEV)")
                if nv and nv.get("counts", {}).get("CRITICAL"):
                    reasons_u.append(f"치명(Critical) CVE {nv['counts']['CRITICAL']}건")
                if nv and nv.get("counts", {}).get("HIGH"):
                    reasons_w.append(f"높음(High) CVE {nv['counts']['HIGH']}건")
                if info.get("latest_minor"):
                    reasons_w.append(f"최신 마이너 {info['latest_minor']} (뒤처진 버전 {len(info['minors'])}개)")
                for m in pend:
                    if m.get("action") in ("system-update", "db-upgrade", "os-upgrade"):
                        reasons_w.append(f"대기 중인 패치: {m.get('action')} {m.get('description', '')[:60]}")
                verdict = "urgent" if reasons_u else ("upgrade" if reasons_w else "ok")
                if d["kind"] in ("EC2", "VM", "ECS") and not cpe:
                    verdict = "unknown"
            rows.append({"key": d["key"], "label": d["label"], "account": d["account"], "region": d["region"],
                         "kind": d["kind"], "engine": d["engine"], "version": d.get("engine_version") or "",
                         "aws": info, "life": life, "cpe": cpe, "note": note, "nvd": nv, "pending": pend,
                         "verdict": verdict, "verdict_text": VERDICT[verdict][0], "verdict_cls": VERDICT[verdict][1],
                         "reasons": reasons_u + reasons_w, "urgent_reasons": reasons_u})
        # 엔진 · 버전별 묶음
        groups: dict = {}
        order = {"urgent": 0, "upgrade": 1, "unknown": 2, "ok": 3}
        for r in rows:
            g = groups.setdefault((r["engine"], r["version"]), {**{k: r[k] for k in ("engine", "version", "aws", "life", "cpe", "note", "nvd")},
                                                              "dbs": [], "verdict": r["verdict"], "reasons": set()})
            g["dbs"].append(r)
            g["reasons"].update(r["reasons"])
            if order[r["verdict"]] < order[g["verdict"]]:
                g["verdict"] = r["verdict"]
        for g in groups.values():
            g["verdict_text"], g["verdict_cls"] = VERDICT[g["verdict"]]
            g["reasons"] = sorted(g["reasons"])
        glist = sorted(groups.values(), key=lambda g: (order[g["verdict"]], g["engine"], g["version"]))
        with self._qlock:
            pending = len(self._queue)
        return {"rows": rows, "groups": glist, "nvd_pending": pending + (1 if self.nvd_running else 0),
                "nvd_enabled": self.enabled, "nvd_error": self.nvd_error, "nvd_keyed": bool(self.api_key),
                "at": now}


def _family(engine: str, version: str) -> str:
    """메이저 계열 표시용 (예: 8.4.3 → 8.4, 16.4 → 16, 16.00.4085.2.v1 → 16)."""
    if engine.startswith(("sqlserver", "oracle")) or engine in ("postgres", "aurora-postgresql", "docdb"):
        return version.split(".")[0]
    return ".".join(version.split(".")[:2])
