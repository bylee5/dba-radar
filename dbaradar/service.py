"""계정 x 리전 병렬 조회, TTL 캐시, 리소스 간 연결(DB ↔ 도메인 ↔ 로그 그룹 ↔ DMS 엔드포인트)."""
from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone

from . import alicloud, aws, terms, vmware
from .aws import AccountSession, merge_auth
from .common import is_excluded_engine, norm_host


DATASETS = ("rds", "ec2", "route53", "logs", "dms", "maint", "recs", "elb", "dmsm", "events", "subs", "sg",
            "s3", "lambda")
# 계정당 1회만 조회하는 글로벌 데이터셋
GLOBAL_DATASETS = ("route53", "s3")

# 리전에 DB 관련 리소스가 있는지 판단할 때 보는 데이터셋 (조회 시각 표시에도 사용)
ACTIVE_DATASETS = ("rds", "ec2", "logs", "dms", "dmsm")

_DNS_CACHE: dict[str, tuple[float, str | None]] = {}
_DNS_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="dns")


def resolve_ips(hosts, ttl: int = 600, timeout: float = 5.0) -> dict[str, str]:
    """호스트명 → IPv4 (RDS 엔드포인트의 현재 IP 확인용). 실패/시간 초과는 생략."""
    now = time.time()
    out, todo = {}, []
    for h in set(hosts):
        ent = _DNS_CACHE.get(h)
        if ent and now - ent[0] < ttl:
            if ent[1]:
                out[h] = ent[1]
        else:
            todo.append(h)

    def one(h):
        try:
            return socket.getaddrinfo(h, None, socket.AF_INET)[0][4][0]
        except OSError:
            return None
    futs = {h: _DNS_POOL.submit(one, h) for h in todo}
    deadline = now + timeout
    for h, f in futs.items():
        try:
            ip = f.result(timeout=max(deadline - time.time(), 0.01))
        except Exception:  # noqa: BLE001 - 시간 초과
            continue
        _DNS_CACHE[h] = (time.time(), ip)
        if ip:
            out[h] = ip
    return out


class TTLCache:
    def __init__(self, ttl: int):
        self.ttl = ttl
        self._data: dict = {}
        self._locks: dict = {}
        self._glock = threading.Lock()
        self.cleared_at = time.time()
        self.gen = 0  # 값이 새로 들어오거나 지워질 때마다 증가 → 스냅샷 재사용 판단

    def get(self, key, loader, max_age: float | None = None):
        """max_age 보다 오래되지 않았으면 캐시 값을 반환, 아니면 loader 로 갱신.
        max_age=None → 값이 있으면 나이와 상관없이 반환(화면 요청용, 기다리지 않음).
        다른 스레드가 갱신 중이면 기존 값이 있는 한 기다리지 않고 기존 값을 반환한다."""
        with self._glock:
            lock = self._locks.setdefault(key, threading.Lock())
            ent = self._data.get(key)
        if ent and (max_age is None or time.time() - ent[0] < max_age):
            return ent[1]
        if ent and not lock.acquire(blocking=False):
            return ent[1]  # 갱신 중 → 기존 값
        if not ent:
            lock.acquire()  # 값이 아예 없으면 (첫 조회) 기다림
        try:
            ent = self._data.get(key)
            if ent and (max_age is None or time.time() - ent[0] < max_age):
                return ent[1]
            val = loader()
            self._data[key] = (time.time(), val)
            self.gen += 1
            return val
        finally:
            lock.release()

    def age(self, key) -> float | None:
        ent = self._data.get(key)
        return time.time() - ent[0] if ent else None

    def stamp(self, key) -> float | None:
        """이 키의 값을 AWS 에서 마지막으로 조회한 시각 (epoch)."""
        ent = self._data.get(key)
        return ent[0] if ent else None

    def peek(self, key):
        ent = self._data.get(key)
        return ent[1] if ent else None

    def oldest(self) -> float | None:
        with self._glock:
            return min((v[0] for k, v in self._data.items()
                        if k[0] in ACTIVE_DATASETS or k[0] in alicloud.DB_DATASETS), default=None)

    def clear(self):
        with self._glock:
            self._data.clear()
            self.cleared_at = time.time()
            self.gen += 1


class Service:
    def __init__(self, config: dict, api=aws, account_factory=AccountSession, history=None, vm_client=None,
                 vim_client=None):
        self.settings = config
        self.history = history
        default_regions = config.get("default_regions") or ["ap-northeast-2"]
        exclude = config.get("exclude_regions") or []
        # aws_auth: 공통 인증 설정(인스턴스 역할 · 허브 Role 등)을 각 계정에 상속
        self.accounts = [account_factory(merge_auth(a, config.get("aws_auth")), default_regions, exclude)
                         for a in config.get("accounts", [])]
        self.by_name = {a.name: a for a in self.accounts}
        # 사내 VMware vCenter (계정 자리에 vCenter 이름, 리전 자리에 on-prem)
        self.vcenters = vmware.vcenters(config)
        self.vm_client = vm_client or vmware.VCenterClient
        self.vim_client = vim_client or vmware.VimClient  # 서버 상태 (vim25 SOAP)
        self.status_last: dict | None = None             # 마지막 서버 상태 (대시보드 카드용)
        self._status_lock = threading.Lock()
        # Alibaba Cloud (계정 자리에 알리바바 계정 이름, 리전은 알리바바 리전 ID)
        self.ali_accounts = alicloud.accounts(config)
        self.ali_pool = ThreadPoolExecutor(max_workers=int((config.get("alicloud") or {}).get("max_workers", 8)),
                                           thread_name_prefix="ali")
        self._ali_denied: dict = {}
        self.api = api
        self.cache = TTLCache(int(config.get("cache_ttl_seconds", 300)))
        # ② DB 관련 리소스가 없는 리전은 이 주기로만 다시 조회 (기본 6시간)
        self.idle_age = int(config.get("idle_region_refresh_seconds", 6 * 3600))
        self.refreshing = False
        self.last_refresh: dict = {}
        self.pool = ThreadPoolExecutor(max_workers=int(config.get("max_workers", 16)), thread_name_prefix="aws")
        self._fns = {
            "rds": api.collect_rds, "ec2": api.collect_ec2_db, "route53": api.collect_route53,
            "logs": api.collect_log_groups, "dms": api.collect_dms,
            "maint": api.collect_maintenance, "recs": api.collect_recommendations,
            "elb": api.collect_elb, "dmsm": api.collect_dms_metrics,
            "events": api.collect_events, "subs": api.collect_event_subs, "sg": api.collect_sg_rules,
            "s3": api.collect_s3, "lambda": api.collect_lambda,
        }
        # 자주 바뀌지 않고 조회량이 많은 데이터셋은 최소 이 주기로만 다시 조회 (S3 는 버킷마다 설정 API 여러 번)
        self.slow = {"s3": int((config.get("s3") or {}).get("refresh_seconds", 6 * 3600))}
        self.lambda_metrics_period = aws.lambda_metrics_period(config)

    # ------------------------------------------------------------------ fan-out
    def _region_active(self, acct_name: str, region: str) -> bool:
        """이 리전에 DB 관련 리소스가 있는지 (아직 모르면 활성으로 간주)."""
        known = False
        for ds in ACTIVE_DATASETS:
            v = self.cache.peek((ds, acct_name, region))
            if v is None:
                return True
            known = True
            if v["rows"]:
                return True
            # 권한 없음은 리소스 유무와 무관 → 활성 판단에서 제외, 그 외 오류는 알 수 없으므로 활성
            if any("AccessDenied" not in e["error"] and "CachedDenied" not in e["error"] for e in v["errors"]):
                return True
        return not known

    def _max_age(self, dataset: str, acct_name: str, region: str, refresh: float | None):
        if refresh is None:
            return None  # 화면 요청: 기다리지 않음
        if refresh > 0 and dataset in self.slow:
            refresh = max(refresh, self.slow[dataset])
        if region not in ("global",) and not self._region_active(acct_name, region):
            return max(refresh, self.idle_age) if refresh > 0 else 0
        return refresh

    def _run(self, dataset: str, acct, region: str, refresh: float | None = None) -> dict:
        def load():
            try:
                return {"rows": self._fns[dataset](acct, region, self.settings), "errors": []}
            except Exception as e:  # noqa: BLE001 - 계정/리전 단위 오류는 화면에 표시하고 계속 진행
                return {"rows": [], "errors": [{"account": acct.name, "region": region, "dataset": dataset,
                                                "error": f"{type(e).__name__}: {e}"}]}
        return self.cache.get((dataset, acct.name, region), load, self._max_age(dataset, acct.name, region, refresh))

    def _regions_of(self, acct, refresh: float | None = None) -> list[str]:
        if refresh is None:
            v = self.cache.peek(("regions", acct.name))
            if v is not None:
                return v
        return self.cache.get(("regions", acct.name), acct.regions,
                              None if refresh is None else max(refresh, self.idle_age) if refresh > 0 else 0)

    def account_names(self) -> list[str]:
        return [a.name for a in self.accounts] + [a.name for a in self.ali_accounts] + [v["name"] for v in self.vcenters]

    def _vms(self, refresh: float | None, accounts=None) -> tuple[list, list, list]:
        rows, errs, scopes = [], [], []
        for vc in self.vcenters:
            if accounts and vc["name"] not in accounts:
                continue

            def load(vc=vc):
                try:
                    return {"rows": vmware.collect(vc, self.vm_client), "errors": []}
                except Exception as e:  # noqa: BLE001
                    return {"rows": [], "errors": [{"account": vc["name"], "region": vmware.REGION, "dataset": "vm",
                                                    "error": f"{type(e).__name__}: {e}"}]}
            res = self.cache.get(("vm", vc["name"], vmware.REGION), load, refresh)
            rows.extend(dict(x) for x in res["rows"])
            errs.extend(res["errors"])
            if not res["errors"]:
                scopes.append(("vm", vc["name"], vmware.REGION))
        return rows, errs, scopes

    # ------------------------------------------------------------------ Alibaba Cloud
    def _ali_max_age(self, acct_name: str, region: str, refresh: float | None):
        if refresh is None:
            return None
        if refresh <= 0:
            return 0
        active = False
        for ds in alicloud.DB_DATASETS:
            v = self.cache.peek((ds, acct_name, region))
            if v is None:
                return refresh
            if v["rows"] or v["errors"]:
                active = True
        return refresh if active else max(refresh, self.idle_age)

    def _ali_run(self, ds: str, acct, region: str, refresh: float | None) -> dict:
        def load():
            den = self._ali_denied.get((acct.name, ds))
            if den and time.time() - den[0] < aws.DENIED_TTL:
                return {"rows": [], "errors": [{"account": acct.name, "region": region, "dataset": ds,
                                                "error": f"CachedDenied: {den[1]}"}]}
            try:
                return {"rows": alicloud.COLLECTORS[ds](acct, region, self.settings), "errors": []}
            except Exception as e:  # noqa: BLE001
                if isinstance(e, alicloud.AliError) and e.denied:
                    self._ali_denied[(acct.name, ds)] = (time.time(), str(e)[:300])
                    msg = f"AccessDenied ({e.code}): {e.message}"
                else:
                    msg = f"{type(e).__name__}: {e}"
                return {"rows": [], "errors": [{"account": acct.name, "region": region, "dataset": ds, "error": msg}]}
        age = self._ali_max_age(acct.name, region, refresh)
        if ds == "ali_oss" and age:  # OSS 도 S3 처럼 버킷마다 설정 API 를 여러 번 → 같은 최소 주기
            age = max(age, self.slow.get("s3", 0))
        return self.cache.get((ds, acct.name, region), load, age)

    def _ali_submit(self, accounts=None, regions=None, refresh: float | None = None):
        """알리바바 계정·리전·데이터셋을 별도 스레드 풀에 제출 (AWS 조회와 동시에 진행)."""
        futures, errors, scopes = [], [], []
        for a in self.ali_accounts:
            if accounts and a.name not in accounts:
                continue
            try:
                regs = self.cache.peek(("ali_regions", a.name)) if refresh is None else None
                if regs is None:
                    regs = self.cache.get(("ali_regions", a.name), a.regions,
                                          None if refresh is None else max(refresh, self.idle_age) if refresh > 0 else 0)
            except Exception as e:  # noqa: BLE001
                errors.append({"account": a.name, "region": "-", "dataset": "regions", "error": f"{type(e).__name__}: {e}"})
                continue
            plan = [(ds, r) for r in regs if not regions or r in regions
                    for ds in alicloud.DATASETS if ds not in alicloud.GLOBAL_DATASETS]
            plan += [(ds, "global") for ds in alicloud.GLOBAL_DATASETS]
            for ds, r in plan:
                scopes.append((ds, a.name, r))
                v = self.cache.peek((ds, a.name, r)) if refresh is None else None
                if v is not None:
                    f = Future()
                    f.set_result(v)
                else:
                    f = self.ali_pool.submit(self._ali_run, ds, a, r, refresh)
                futures.append((ds, f))
        return futures, errors, scopes

    @staticmethod
    def _ali_collect(futures, errors):
        dbs, sgs, dts = [], [], []
        extra: dict[str, list] = {k: [] for k in set(alicloud.EXTRA_DATASETS.values())}
        for ds, f in futures:
            res = f.result()
            errors.extend(res["errors"])
            for x in res["rows"]:
                x = dict(x)
                if x.get("_sg"):
                    sgs.append(x)
                elif ds == "ali_dts":
                    dts.append(x)
                elif ds in alicloud.EXTRA_DATASETS:
                    extra[alicloud.EXTRA_DATASETS[ds]].append(x)
                else:
                    dbs.append(x)
        # 목록은 받았지만 일부 세부 조회 권한이 없는 경우 (해당 항목만 빈 값) — 계정별로 한 줄 안내
        for acct in sorted({x["account"] for x in dbs} | {e["account"] for e in errors}):
            apis = alicloud.partial_denied(acct)
            if apis:
                errors.append({"account": acct, "region": "-", "dataset": "ali_partial",
                               "error": "PartialDenied: 일부 세부 조회 권한 없음 (해당 항목은 빈 값) — " + ", ".join(apis)})
        uniq = {(e["account"], e["region"], e["dataset"], e["error"]): e for e in errors}
        return dbs, sgs, dts, list(uniq.values()), extra

    def all_regions(self) -> list[str]:
        regs: set[str] = {vmware.REGION} if self.vcenters else set()
        for a in self.ali_accounts:
            regs.update(self.cache.peek(("ali_regions", a.name)) or [])
        for a in self.accounts:
            try:
                regs.update(self._regions_of(a))
            except Exception:  # noqa: BLE001
                pass
        return sorted(regs)

    def _submit(self, ds, acct, region, refresh):
        """화면 요청(refresh=None)이고 캐시에 값이 있으면 즉시 반환 — 수집기가 스레드 풀을 쓰고 있어도 기다리지 않음."""
        if refresh is None:
            v = self.cache.peek((ds, acct.name, region))
            if v is not None:
                f = Future()
                f.set_result(v)
                return f
        return self.pool.submit(self._run, ds, acct, region, refresh)

    @property
    def ready(self) -> bool:
        """첫 전체 조회가 끝났는지."""
        return bool(self.last_refresh)

    def load(self, datasets=DATASETS, accounts=None, regions=None, refresh: float | None = None) -> tuple[dict, list]:
        """여러 데이터셋을 한 번에 병렬 조회. route53 은 계정 간 매칭을 위해 항상 전체 계정 조회."""
        futures: list = []
        errors: list = []
        self._last_scopes = scopes = []
        for ds in datasets:
            for a in self.accounts:
                if ds != "route53" and accounts and a.name not in accounts:
                    continue
                if ds in GLOBAL_DATASETS:
                    futures.append((ds, self._submit(ds, a, "global", refresh)))
                    scopes.append((ds, a.name, "global"))
                    continue
                try:
                    regs = self._regions_of(a, refresh)
                except Exception as e:  # noqa: BLE001
                    errors.append({"account": a.name, "region": "-", "dataset": "regions", "error": str(e)})
                    continue
                for r in regs:
                    if regions and r not in regions:
                        continue
                    futures.append((ds, self._submit(ds, a, r, refresh)))
                    scopes.append((ds, a.name, r))
        out: dict[str, list] = {ds: [] for ds in datasets}
        for ds, f in futures:
            res = f.result()
            out[ds].extend(dict(x) for x in res["rows"])  # 캐시 원본을 변경하지 않도록 얕은 복사
            errors.extend(res["errors"])
        # 같은 오류(예: regions 실패)가 데이터셋마다 중복되지 않도록 정리
        uniq = {(e["account"], e["region"], e["dataset"], e["error"]): e for e in errors}
        return out, list(uniq.values())

    # ------------------------------------------------------------------ linking
    SNAPSHOT_REUSE_SECONDS = 60

    def _memo_key(self):
        return (self.cache.gen, (self.last_refresh or {}).get("at"), getattr(self, "interval", None))

    def snapshot(self, accounts=None, regions=None, refresh: float | None = None) -> dict:
        """refresh=None: 캐시 값 그대로(화면). 숫자: 그보다 오래된 항목을 다시 조회(수집기). 0: 전부 다시 조회.
        화면 요청(전체 · refresh=None)은 수집 데이터가 바뀌지 않았으면 조립해 둔 스냅샷을 재사용한다 (최대 60초)."""
        if accounts is None and regions is None and refresh is None:
            memo = getattr(self, "_memo", None)
            if memo and memo[0] == self._memo_key() and time.time() - memo[1] < self.SNAPSHOT_REUSE_SECONDS:
                return memo[2]
            snap = self._snapshot(None, None, None)
            self._memo = (self._memo_key(), time.time(), snap)
            return snap
        return self._snapshot(accounts, regions, refresh)

    def _snapshot(self, accounts=None, regions=None, refresh: float | None = None) -> dict:
        want_vm = self.vcenters and (not regions or vmware.REGION in regions)
        vm_future = self.pool.submit(self._vms, refresh, accounts) if want_vm else None
        ali_futures, ali_errs, ali_scopes = self._ali_submit(accounts, regions, refresh) if self.ali_accounts else ([], [], [])
        data, errors = self.load(DATASETS, accounts, regions, refresh)
        vm_rows, vm_errs, vm_scopes = vm_future.result() if vm_future else ([], [], [])
        ali_dbs, ali_sgs, ali_dts, ali_errs, ali_extra = self._ali_collect(ali_futures, ali_errs)
        vm_scopes = vm_scopes + ali_scopes
        errors = errors + vm_errs + ali_errs
        data["sg"] = data["sg"] + ali_sgs
        for k, rows in ali_extra.items():  # 알리바바 유지관리 · 이벤트 · PrivateZone · LB · OSS · FC 를 같은 목록에
            data[k] = data[k] + rows
        dbs = [d for d in data["rds"] + data["ec2"] + vm_rows + ali_dbs if not is_excluded_engine(d.get("engine"))]
        dbs.sort(key=lambda d: (d["account"], d["region"], d["kind"], d.get("cluster_id") or d["id"], d["role"] != "cluster", d["id"]))
        db_by_key = {d["key"]: d for d in dbs}
        for d in dbs:
            d["domains"], d["log_groups"], d["dms_endpoints"], d["elb"] = [], [], [], []
            d["label"] = d.get("name") if (d["kind"] in ("EC2", "VM") or d.get("cloud") == "ali") \
                and d.get("name") not in (None, "", d["id"]) else d["id"]

        # 1) 엔드포인트 인덱스
        ep_index: dict[str, str] = {}
        for d in dbs:
            for h in [d.get("endpoint"), d.get("reader_endpoint"), *d.get("extra_endpoints", []),
                      d.get("private_ip"), d.get("public_ip")]:
                if h:
                    ep_index.setdefault(norm_host(h), d["key"])

        # 1-1) ELB 대상 → DB (인스턴스 ID / IP). DB 하나만 가리키는 LB 는 DNS 를 엔드포인트 인덱스에 추가
        elbs = data["elb"]
        by_iid = {(d["account"], d["region"], d["id"]): d["key"] for d in dbs if d["kind"] in ("EC2", "ECS")}
        by_ip = {(d["account"], d["region"], d["private_ip"]): d["key"] for d in dbs if d.get("private_ip")}
        ip_targets = {(x["account"], x["region"], t["id"]) for x in elbs if x["target_type"] == "ip" for t in x["targets"]}
        if ip_targets - set(by_ip):
            regs = {(a, r) for a, r, _ in ip_targets}
            insts = [d for d in dbs if d["kind"] != "EC2" and d["role"] == "instance" and d.get("endpoint")
                     and (d["account"], d["region"]) in regs]
            ips = resolve_ips(d["endpoint"] for d in insts)
            for d in insts:
                if ips.get(d["endpoint"]):
                    d["resolved_ip"] = ips[d["endpoint"]]
                    by_ip.setdefault((d["account"], d["region"], d["resolved_ip"]), d["key"])
        lb_dbs: dict[str, set] = {}
        for x in elbs:
            x["db_targets"] = []
            for t in x["targets"]:
                if x["target_type"] == "instance":
                    k = by_iid.get((x["account"], x["region"], t["id"]))
                elif x["target_type"] == "ip":
                    k = by_ip.get((x["account"], x["region"], t["id"]))
                else:
                    k = None
                if not k:
                    continue
                db = db_by_key[k]
                x["db_targets"].append({**t, "db_key": k, "db_label": db["label"]})
                lb_dbs.setdefault(x["dns"], set()).add(k)
                db["elb"].append({"lb_name": x["lb_name"], "lb_type": x["lb_type"], "scheme": x["scheme"],
                                  "dns": x["dns"], "listeners": x["listeners"], "tg_name": x["tg_name"],
                                  "tg_arn": x["tg_arn"], "target_type": x["target_type"], "target": t["id"],
                                  "port": t["port"], "health": t["health"], "reason": t["reason"],
                                  "account": x["account"], "region": x["region"]})
        for dns, keys in lb_dbs.items():
            if len(keys) == 1 and dns:
                k = next(iter(keys))
                ep_index.setdefault(norm_host(dns), k)
                ep_index.setdefault(norm_host("dualstack." + dns), k)

        # 2) Route 53 레코드 → DB (CNAME 체인 최대 5단계 추적)
        zones = [r for r in data["route53"] if r["type"] == "zone"]
        records = [r for r in data["route53"] if r["type"] == "record"]
        rec_map: dict[str, list[str]] = {}
        for r in records:
            rec_map.setdefault(norm_host(r["name"]), []).extend(r["values"])

        def resolve(host: str, depth: int = 0, seen=None):
            h = norm_host(host)
            seen = seen or set()
            if h in ep_index:
                return ep_index[h], [h]
            if depth < 5 and h in rec_map and h not in seen:
                seen.add(h)
                for v in rec_map[h]:
                    k, chain = resolve(v, depth + 1, seen)
                    if k:
                        return k, [h, *chain]
            return None, [h]

        for r in records:
            r["db_key"], r["chain"] = None, []
            for v in r["values"]:
                k, chain = resolve(v)
                if k:
                    r["db_key"], r["chain"] = k, chain
                    break
            if r["db_key"]:
                db = db_by_key[r["db_key"]]
                r["db_label"] = f'{db["account"]} / {db["region"]} / {db["label"]}'
                db["domains"].append({"name": r["name"], "zone": r["zone"], "rtype": r["rtype"],
                                      "zone_account": r["account"], "chain": r["chain"]})

        # 3) 로그 그룹 → DB
        rds_ids = {(d["account"], d["region"], d["role"], d["id"]): d["key"] for d in dbs if d["kind"] != "EC2"}
        ec2_dbs = [d for d in dbs if d["kind"] == "EC2"]
        for g in data["logs"]:
            key = None
            if g["source"] in ("RDS", "DocDB", "Neptune"):
                key = rds_ids.get((g["account"], g["region"], g["db_role"], g["db_id"]))
            elif g["source"] == "EC2":
                lname = g["name"].lower()
                for d in ec2_dbs:
                    if d["account"] != g["account"] or d["region"] != g["region"]:
                        continue
                    n = (d.get("name") or "").lower()
                    if d["id"].lower() in lname or (len(n) >= 3 and n in lname):
                        key = d["key"]
                        break
            elif g["source"] == "DMS":
                g["db_label"] = g["db_id"]
            if key:
                g["db_key"] = key
                g["db_label"] = db_by_key[key]["label"]
                db_by_key[key]["log_groups"].append(g)
        for d in ec2_dbs:  # EC2 는 RDS 처럼 export 설정이 없으므로 매칭된 로그 그룹으로 표시
            d["log_exports"] = sorted({g["log_type"] for g in d["log_groups"]})

        # 4) DMS 엔드포인트 → DB (서버명이 내부 도메인이어도 체인으로 추적)
        for e in data["dms"]:
            if e["kind"] != "endpoint" or not e.get("server"):
                continue
            k, chain = resolve(e["server"])
            if k:
                e["db_key"], e["db_label"] = k, db_by_key[k]["label"]
                db_by_key[k]["dms_endpoints"].append(e)

        # 5) 유지관리 / 권장사항 → DB (ARN, EC2 인스턴스 ID 로 매칭)
        by_arn = {d["arn"]: d["key"] for d in dbs if d.get("arn")}
        by_ec2 = {(d["account"], d["region"], d["id"]): d["key"] for d in dbs if d["kind"] == "EC2"}
        by_ref = {(d["account"], d["region"], d["kind"], d["id"]): d["key"] for d in dbs if d.get("cloud") == "ali"}
        for d in dbs:
            d["maint"], d["recs"] = [], []
        maint = []
        for m in data["maint"]:
            if m.get("db_ref"):  # 알리바바: (계정, 리전, 유형, ID)
                k = by_ref.get(tuple(m["db_ref"]))
            else:
                k = by_arn.get(m["arn"]) if m["source"] == "RDS" else by_ec2.get((m["account"], m["region"], m["arn"]))
            if m["source"] == "EC2" and not k:
                continue  # DB 가 아닌 EC2 의 이벤트는 제외
            m["db_key"] = k
            if k:
                m["db_label"] = db_by_key[k]["label"]
                db_by_key[k]["maint"].append(m)
            maint.append(m)
        for r in data["recs"]:
            k = by_arn.get(r["arn"])
            if k:
                r["db_key"], r["db_label"] = k, db_by_key[k]["label"]
                db_by_key[k]["recs"].append(r)

        # 6) DMS 복제 인스턴스: API(권한 있을 때) + CloudWatch 지표 + 로그 그룹을 합쳐서 구성
        task_by_res = {(x["account"], x["region"], x["resource_id"]): x for x in data["dms"]
                       if x["kind"] in ("task", "serverless") and x.get("resource_id")}
        dms_inst: dict[tuple, dict] = {}

        def inst(a, r, i):
            return dms_inst.setdefault((a, r, i), {"account": a, "region": r, "id": i, "api": None, "task_ids": [],
                                                   "tasks": [], "log_group": None, "sources": []})
        for x in data["dms"]:
            if x["kind"] == "instance":
                it = inst(x["account"], x["region"], x["id"])
                it["api"] = x
                it["sources"].append("API")
        for x in data["dms"]:
            if x["kind"] == "task" and (x["account"], x["region"], x["instance"]) in dms_inst:
                dms_inst[(x["account"], x["region"], x["instance"])]["tasks"].append(x)
        for m in data["dmsm"]:
            it = inst(m["account"], m["region"], m["instance"])
            it["task_ids"] = m["task_ids"]
            it["sources"].append("메트릭")
        for g in data["logs"]:
            if g["source"] == "DMS" and g["log_type"] == "task":
                it = inst(g["account"], g["region"], g["db_id"])
                it["log_group"] = g
                it["sources"].append("로그")
        # 태스크별 CloudWatch 로그 위치 (DMS 규칙: dms-tasks-<인스턴스>/dms-task-<리소스 ID>,
        # Serverless 는 dms-serverless-replication-<리소스 ID>). 로그 그룹 목록에 있으면 log_found.
        dms_groups = {(g["account"], g["region"], g["name"]) for g in data["logs"] if g["source"] == "DMS"}
        # 마지막 오류 시각: 태스크의 가장 최근 failure 이벤트 → 없으면 중지 시각(StopDate)
        fail_at: dict = {}
        for e in data["events"]:
            if e.get("rtype") == "event" and e.get("service") == "DMS" and e.get("date") \
                    and "failure" in [c.lower() for c in e.get("categories") or []]:
                k = (e["account"], e["region"], e["source_id"])
                if k not in fail_at or e["date"] > fail_at[k]:
                    fail_at[k] = e["date"]
        sl_groups = {(g["account"], g["region"], g["db_id"]): g["name"] for g in data["logs"]
                     if g["source"] == "DMS" and g["log_type"] == "serverless"}
        for x in data["dms"]:
            a, r = x["account"], x["region"]
            if x["kind"] in ("task", "serverless"):
                x["error_at"], x["error_at_src"] = None, None
                if x.get("last_failure") or x.get("stop_reason"):
                    ev = fail_at.get((a, r, x["id"]))
                    if ev:
                        x["error_at"], x["error_at_src"] = ev, "failure 이벤트"
                    elif x.get("stopped"):
                        x["error_at"], x["error_at_src"] = x["stopped"], "중지 시각"
                x["error_at_ms"] = int(x["error_at"].timestamp() * 1000) if x["error_at"] else None
            if x["kind"] == "task":
                inst_ok = x.get("instance") and not str(x["instance"]).startswith("arn:")
                x["log_group"] = f"dms-tasks-{x['instance']}" if inst_ok else None
                x["log_stream"] = f"dms-task-{x['resource_id']}" if inst_ok else None
                x["log_found"] = bool(inst_ok) and (a, r, x["log_group"]) in dms_groups
            elif x["kind"] == "serverless":
                found = sl_groups.get((a, r, x["resource_id"]))
                x["log_group"] = found or f"dms-serverless-replication-{x['resource_id']}"
                x["log_stream"] = None
                x["log_found"] = bool(found)
        # 존재 여부: API 로 조회된 계정·리전이면 목록에 없는 인스턴스는 삭제된 것 (로그 그룹은 삭제 후에도 남음).
        # API 권한이 없으면 메트릭(최근 2주에 데이터가 있는 지표만 조회됨) 유무로 추정.
        dms_denied = {(e["account"], e["region"]) for e in errors if e.get("dataset") == "dms"}
        for it in dms_inst.values():
            known = {t["resource_id"] for t in it["tasks"]}
            it["n_tasks"] = len(known | set(it["task_ids"]))
            if it["api"]:
                it["state"] = "live"
            elif (it["account"], it["region"]) not in dms_denied:
                it["state"] = "deleted"
            elif "메트릭" in it["sources"]:
                it["state"] = "recent"
            else:
                it["state"] = "unknown"
        dms_instances = sorted(dms_inst.values(), key=lambda x: (x["account"], x["region"], x["id"]))

        # 7) 이벤트 / 이벤트 구독 → DB
        db_by_id = {(d["account"], d["region"], d["role"], d["id"]): d for d in dbs if d["kind"] != "EC2"}
        for d in dbs:
            d["events"], d["subs"] = [], []
        events, denied = [], []
        for e in data["events"]:
            if e["rtype"] == "denied":
                denied.append(e)
                continue
            e["kind"], e["db_key"], e["db_label"] = e["service"], None, ""
            if e.get("db_ref"):  # 알리바바 RDS 이벤트
                k = by_ref.get(tuple(e["db_ref"]))
                if k:
                    d = db_by_key[k]
                    e["db_key"], e["db_label"], e["kind"] = k, d["label"], d["kind"]
                    d["events"].append(e)
            elif e["service"] == "RDS":
                sid = e["source_id"]
                role = {"db-instance": "instance", "db-cluster": "cluster"}.get(e["source_type"])
                if e["source_type"] in ("db-snapshot", "db-cluster-snapshot") and sid.startswith("rds:"):
                    # 자동 스냅샷 이름: rds:<DB 식별자>-YYYY-MM-DD-HH-MM
                    sid, role = sid[4:].rsplit("-", 5)[0], ("cluster" if e["source_type"] == "db-cluster-snapshot" else "instance")
                d = db_by_id.get((e["account"], e["region"], role, sid)) if role else None
                if d:
                    e["db_key"], e["db_label"], e["kind"] = d["key"], d["label"], d["kind"]
                    d["events"].append(e)
            events.append(e)
        # EC2 예약 이벤트(유지관리 데이터)도 이벤트 화면에 포함
        for m in maint:
            if m["source"] == "EC2":
                events.append({"account": m["account"], "region": m["region"], "rtype": "event", "service": "EC2",
                               "kind": "EC2", "source_type": "instance", "source_id": m.get("db_label") or m["arn"],
                               "message": f'[예약 이벤트] {m.get("action", "")} {m.get("description", "")}'.strip(),
                               "categories": ["scheduled"], "date": m.get("current_apply"),
                               "db_key": m.get("db_key"), "db_label": m.get("db_label", "")})
        events.sort(key=lambda e: e["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)

        subs = [x for x in data["subs"] if x["rtype"] in ("sub", "rule")]
        denied += [x for x in data["subs"] if x["rtype"] == "denied"]
        receivers = {(x["account"], x["region"], x["topic"]): x["receivers"] for x in data["subs"] if x["rtype"] == "topic"}
        for s in subs:
            s["receivers"] = receivers.get((s["account"], s["region"], s["topic"]), []) if s["topic"] else []
            s["covered"] = []
            if s["rtype"] != "sub" or not s["enabled"]:
                continue
            role = {"db-instance": "instance", "db-cluster": "cluster"}.get(s["source_type"])
            for d in dbs:
                if d["kind"] == "EC2" or (d["account"], d["region"]) != (s["account"], s["region"]):
                    continue
                if s["source_type"] == "(전체)" or (role == d["role"] and (not s["source_ids"] or d["id"] in s["source_ids"])):
                    d["subs"].append(s)
                    s["covered"].append(d["key"])
        snap_events = {"events": events, "subs": subs, "denied": denied}

        # 8) Lambda → DB: 환경변수 값의 호스트명(도메인 체인 포함) + DB 보안그룹이 Lambda 보안그룹을 허용
        sg_index = {(g["account"], g["region"], g["id"]): g for g in data["sg"]}
        sg_refs: dict[tuple, list] = {}
        for d in dbs:
            d["lambdas"] = []
            if d["role"] != "cluster" and d.get("cluster_id"):
                continue  # 클러스터 멤버는 클러스터로 대표
            for s in d.get("security_groups") or []:
                g = sg_index.get((d["account"], d["region"], s.split(" ")[0]))
                for r in (g or {}).get("rules", []):
                    for ref in r["sg_refs"]:
                        if ref:
                            sg_refs.setdefault((d["account"], d["region"], ref), []).append((d["key"], r["port_text"]))
        for f in data["lambda"]:
            links: dict[str, set] = {}
            for h in f.get("env_hosts", []):
                k, _ = resolve(h)
                if k:
                    links.setdefault(k, set()).add("환경변수")
            for sg in f.get("security_groups", []):
                for k, port in sg_refs.get((f["account"], f["region"], sg), []):
                    links.setdefault(k, set()).add(f"보안그룹 허용 ({port})")
            f["db_links"] = [{"db_key": k, "db_label": db_by_key[k]["label"], "via": sorted(v)} for k, v in links.items()]
            for k in links:
                db_by_key[k]["lambdas"].append(f)

        snap = {"dbs": dbs, "db_by_key": db_by_key, "s3": data["s3"], "lambdas": data["lambda"], "zones": zones, "records": records,
                "logs": data["logs"], "dms": data["dms"], "maint": maint, "recs": data["recs"], "elbs": elbs, "dms_instances": dms_instances,
                "dms_task_by_res": task_by_res, **snap_events, "sg_index": sg_index, "dts": ali_dts,
                "errors": errors,
                "scopes": list(self._last_scopes) + vm_scopes, "fetched_at": self.cache.oldest(),
                "ds_at": self._ds_at(list(self._last_scopes) + vm_scopes), "interval": getattr(self, "interval", None),
                "ds_period": self.periods(), "idle_age": self.idle_age,
                "lambda_metrics_period": self.lambda_metrics_period,
                "ds_note": {"lambda": f"호출·오류 지표는 {self.lambda_metrics_period // 3600}시간마다"},
                "last_refresh": {**self.last_refresh, "at_dt": datetime.fromtimestamp(self.last_refresh["at"], timezone.utc)}
                if self.last_refresh else {}}
        if self.history is not None and not accounts and not regions:
            try:
                self.history.record(snap)
            except Exception as e:  # noqa: BLE001 - 이력 기록 실패가 화면을 막지 않도록
                snap["errors"] = errors + [{"account": "-", "region": "-", "dataset": "history", "error": str(e)}]
        return snap

    def _collect(self, refresh: float):
        self.refreshing = True
        t = time.time()
        try:
            self.snapshot(refresh=refresh)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.refreshing = False
            self.last_refresh = {"at": time.time(), "seconds": round(time.time() - t, 1)}
            for cb in list(self.after_refresh):
                try:
                    cb()
                except Exception:  # noqa: BLE001
                    pass

    after_refresh: list = []

    def _ds_at(self, scopes) -> dict:
        """데이터셋별 조회 시각: 계정·리전마다 따로 캐시되므로 가장 오래된/최근 시각을 함께 기록."""
        out: dict = {}
        for key in scopes:
            ts = self.cache.stamp(tuple(key))
            if ts is None:
                continue
            d = datetime.fromtimestamp(ts, timezone.utc)
            o = out.setdefault(key[0], {"min": d, "max": d, "n": 0})
            o["min"], o["max"], o["n"] = min(o["min"], d), max(o["max"], d), o["n"] + 1
        return out

    def periods(self) -> dict:
        """데이터셋별 자동 갱신 주기(초). 수집기 주기, 단 S3 처럼 느린 데이터셋은 별도 최소 주기."""
        iv = getattr(self, "interval", None)
        if not iv:
            return {}
        return {ds: max(iv, self.slow.get(ds, 0)) for ds in list(self._fns) + ["vm"] + list(alicloud.DATASETS)}

    def start_collector(self, interval: int):
        """주기적으로 전체 조회 → 캐시 유지 + 변경 이력 기록. 화면은 이 결과만 읽으므로 기다리지 않는다."""
        self.interval = interval
        self._wake = threading.Event()
        self._force = False

        def loop():
            while True:
                t = time.time()
                force, self._force = self._force, False
                # 주기보다 조금 일찍 만료로 보고 갱신 (주기마다 한 번씩 확실히 갱신되도록)
                self._collect(0 if force else max(interval - 30, 30))
                self._wake.wait(timeout=max(10, interval - (time.time() - t)))
                self._wake.clear()
        threading.Thread(target=loop, name="collector", daemon=True).start()

    def request_refresh(self):
        """[새로고침]: 백그라운드에서 전체 재조회 (화면은 기존 데이터로 계속 응답)."""
        self.api.clear_denied()
        self.api.clear_metric_cache()
        self._force = True
        if getattr(self, "_wake", None):
            self._wake.set()
        else:
            threading.Thread(target=self._collect, args=(0,), daemon=True).start()

    # ------------------------------------------------------------------ 서버 상태
    def server_status(self, max_age: float = 60) -> dict:
        """모든 서버의 지금 CPU · 메모리 · /data · 연결 수 (max_age 초 안의 결과는 다시 쓰고, 동시에 한 번만 조회)."""
        from . import serverstatus
        last = self.status_last
        if last and time.time() - last["ts"] < max_age:
            return last
        with self._status_lock:
            last = self.status_last
            if last and time.time() - last["ts"] < max_age:
                return last
            st = serverstatus.settings(self.settings)
            res = serverstatus.collect(self, self.snapshot(), st, self.vim_client)
            res.update(ts=time.time(), summary=serverstatus.summary(res["tiles"]), st=st)
            self.status_last = res
            return res

    # ------------------------------------------------------------------ on-demand (캐시 X)
    def ali_acct(self, name: str):
        return next((a for a in self.ali_accounts if a.name == name), None)

    def ali_log_events(self, d: dict, log_type: str, minutes: int = 1440, limit: int = 200):
        """알리바바 DB 로그 (오류 · 슬로 쿼리) — 화면 요청 시 실시간."""
        acct = self.ali_acct(d["account"])
        if acct is None:
            raise KeyError(f"unknown account: {d['account']}")
        return alicloud.dblogs.fetch(acct, d, log_type, minutes, limit)

    def _acct(self, name: str):
        if name not in self.by_name:
            raise KeyError(f"unknown account: {name}")
        return self.by_name[name]

    def log_streams(self, account, region, group):
        return self.api.list_log_streams(self._acct(account), region, group)

    def log_events(self, account, region, group, stream, minutes, pattern, limit, start_ms=None, end_ms=None):
        return self.api.fetch_log_events(self._acct(account), region, group, stream, minutes, pattern, limit,
                                         start_ms=start_ms, end_ms=end_ms)

    def dms_events(self, account, region, source_type, source_id):
        return self.api.dms_events(self._acct(account), region, source_type, source_id)

    def dms_task(self, account, region, arn):
        return self.api.dms_task_detail(self._acct(account), region, arn)


def summarize(snap: dict) -> list[dict]:
    """대시보드: 계정 x 리전별 집계."""
    rows: dict = {}

    def row(a, r):
        return rows.setdefault((a, r), {"account": a, "region": r, "RDS": 0, "Aurora": 0, "DocDB": 0, "Neptune": 0,
                                        "EC2": 0, "VM": 0, "clusters": 0, "no_domain": 0, "no_logs": 0, "log_groups": 0,
                                        "log_never_expire": 0, "log_bytes": 0, "dms_instances": 0, "dms_tasks": 0,
                                        "dms_failed": 0, "s3": 0, "s3_bytes": 0, "lambdas": 0, "lambda_db": 0})

    for d in snap["dbs"]:
        x = row(d["account"], d["region"])
        if d["role"] == "cluster":
            x["clusters"] += 1
        else:
            x[d["kind"]] = x.get(d["kind"], 0) + 1
        # 도메인/로그는 클러스터 단위 또는 단독 인스턴스 단위로 판단
        if (d["role"] == "cluster" or not d.get("cluster_id")) and terms.cloud_of(d) in ("aws", "ali"):
            if not d["domains"]:          # Route 53 · PrivateZone
                x["no_domain"] += 1
            if terms.cloud_of(d) == "aws" and not d["log_exports"] and not d["log_groups"]:
                x["no_logs"] += 1         # 알리바바는 DB 로그 API 로 항상 조회 가능 (내보내기 설정 없음)
    for g in snap["logs"]:
        x = row(g["account"], g["region"])
        x["log_groups"] += 1
        x["log_bytes"] += g["stored_bytes"] or 0
        if not g["retention_days"]:
            x["log_never_expire"] += 1
    for t in snap["dms"]:
        x = row(t["account"], t["region"])
        if t["kind"] == "instance":
            x["dms_instances"] += 1
        elif t["kind"] in ("task", "serverless"):
            x["dms_tasks"] += 1
            if str(t.get("status", "")).lower() in ("failed", "error", "stopped") and t.get("last_failure"):
                x["dms_failed"] += 1
    for t in snap.get("dts", []):
        x = row(t["account"], t["region"])
        x["dts_jobs"] = x.get("dts_jobs", 0) + 1
        if t.get("status_norm") == "failed":
            x["dts_failed"] = x.get("dts_failed", 0) + 1
    for b in snap.get("s3", []):
        x = row(b["account"], b["region"])
        x["s3"] += 1
        x["s3_bytes"] += b.get("size_bytes") or 0
    for f in snap.get("lambdas", []):
        x = row(f["account"], f["region"])
        x["lambdas"] += 1
        if f.get("db_links"):
            x["lambda_db"] += 1
    return sorted(rows.values(), key=lambda r: (r["account"], r["region"]))


def now_utc():
    return datetime.now(timezone.utc)
