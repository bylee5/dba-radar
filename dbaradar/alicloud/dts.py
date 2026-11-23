"""DTS 데이터 이전 · 동기화 작업."""
from __future__ import annotations

from .base import region_safe
from .client import CLOUD, AliAccount, AliError, parse_time


DTS_STATUS = {"Migrating": "running", "Synchronizing": "running", "Finished": "finished", "Failed": "failed",
              "MigrationFailed": "failed", "SynchronizationFailed": "failed", "Suspending": "stopped",
              "Paused": "stopped", "NotStarted": "created", "Prechecking": "starting", "PrecheckFailed": "failed",
              "Initializing": "starting", "InitializeFailed": "failed", "Retrying": "starting", "Stopped": "stopped"}


@region_safe
def collect_dts(acct: AliAccount, region: str, settings: dict) -> list[dict]:
    rows = []
    for jtype in ("MIGRATION", "SYNC"):
        try:
            jobs = acct.pages("dts", region, "DescribeDtsJobs", "DtsJobList", {"JobType": jtype}, page_size=100)
        except AliError as e:
            if e.denied:
                raise
            continue
        for j in jobs:
            src, dst = j.get("SourceEndpoint") or {}, j.get("DestinationEndpoint") or {}
            init = j.get("DataInitializationStatus") or {}
            sync = j.get("DataSynchronizationStatus") or {}
            pct = init.get("Percent")
            try:
                pct = int(float(str(pct).rstrip("%"))) if pct not in (None, "") else None
            except ValueError:
                pct = None

            def ep_text(e):
                inst = e.get("InstanceID") or e.get("Ip") or ""
                return (inst + (f':{e["Port"]}' if e.get("Port") and not e.get("InstanceID") else "")) or "-"
            rows.append({
                "cloud": CLOUD, "account": acct.name, "region": region, "kind": "dts",
                "id": j.get("DtsJobId") or j.get("DtsInstanceID"), "name": j.get("DtsJobName") or "",
                "job_type": {"MIGRATION": "마이그레이션", "SYNC": "동기화"}[jtype],
                "status": j.get("Status") or "", "status_norm": DTS_STATUS.get(j.get("Status") or "", (j.get("Status") or "").lower()),
                "source": ep_text(src), "source_engine": src.get("EngineName") or "", "source_region": src.get("Region") or "",
                "target": ep_text(dst), "target_engine": dst.get("EngineName") or "", "target_region": dst.get("Region") or "",
                "progress": pct, "init_status": init.get("Status") or "", "sync_status": sync.get("Status") or "",
                "delay_ms": j.get("Delay"), "checkpoint": j.get("Checkpoint"),
                "error": j.get("ErrorMessage") or sync.get("ErrorMessage") or init.get("ErrorMessage") or "",
                "created": parse_time(j.get("CreateTime")), "finished": parse_time(j.get("FinishTime")),
                "pay_type": j.get("PayType"), "instance_class": j.get("DtsJobClass") or "",
            })
    return rows
