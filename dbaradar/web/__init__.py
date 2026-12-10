"""DBA Radar 웹 화면 (Flask).

모듈 구성
  core      Flask 객체 · 실행 중 상태 (Service, 표시 시간대, 버전 분석)
  filters   템플릿 필터 · 전역 함수
  context   화면 공통 (계정 · 리전 · 클라우드 필터, page(), fsnap())
  audit     감사 로그 훅 (모든 요청을 IP 기준으로 기록, auth 보다 먼저 등록)
  auth      Basic 인증 · 첫 수집 대기 · 새로고침
  views/    화면별 라우트 (dashboard · inventory · aws_pages · replication · network · versions · notify_settings · people · audit)

라우트는 모두 core.app 하나에 등록되므로 url_for('inventory') 같은 엔드포인트 이름은 함수 이름 그대로다.
"""
from __future__ import annotations

import os
import threading
from datetime import timedelta, timezone

import yaml
from flask import Flask

from ..audit import AuditLog
from ..history import History
from ..notify import Notifier
from ..notify.slack import SlackError
from ..people import Directory
from ..service import Service
from ..versions import VersionAnalyzer
from . import core
from . import audit as _audit_hooks, auth, filters  # noqa: F401  (등록 순서: 감사 로그 → 인증 → 필터 → 화면)
from .core import app, svc
from .views import audit, aws_pages, dashboard, inventory, network, notify_settings, people, replication, versions  # noqa: F401


def create_app(config_path: str | None = None, demo: bool = False) -> Flask:
    """설정을 읽어 Service 를 만들고 백그라운드 수집을 시작한다 (demo=True 면 가짜 응답)."""
    if demo:
        from .. import alicloud, aws
        from ..demo import DEMO_CONFIG, FakeAccount, FakeVCenter, FakeVim, demo_ali_call, demo_ali_oss, demo_ali_roa
        alicloud.AliAccount.call = demo_ali_call  # 데모: 알리바바 API 대신 고정 응답 (OSS · FC 포함)
        alicloud.AliAccount.oss = demo_ali_oss
        alicloud.AliAccount.roa = demo_ali_roa
        cfg = DEMO_CONFIG
        core.SERVICE = Service(cfg, api=aws, account_factory=FakeAccount, vm_client=FakeVCenter, vim_client=FakeVim,
                               history=History(os.path.join("data", "history-demo.db")))
        network.NET_DIR = os.path.join("data", "netcheck-demo")  # 데모 결과가 실제 결과와 섞이지 않도록
    else:
        path = config_path or os.environ.get("DBARADAR_CONFIG", "config.yaml")
        if not os.path.exists(path):
            raise SystemExit(f"설정 파일이 없습니다: {path}  (config.example.yaml 을 복사해서 작성하거나 --demo 로 실행)")
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        hconf = cfg.get("history") or {}
        core.SERVICE = Service(cfg, history=History(hconf.get("db_path", os.path.join("data", "history.db"))))
    # 감사 로그: 모든 요청을 접속 IP 기준으로 기록 (데모는 따로)
    core.AUDIT = AuditLog.from_config(cfg, os.path.join("data", "audit-demo.db" if demo else "audit.db"))
    core.DISPLAY_TZ = timezone(timedelta(hours=float(cfg.get("display_utc_offset_hours", 9))))
    app.config["DEMO"] = demo
    # 백그라운드 주기 조회: 시작 즉시 1회 + 캐시 만료 주기마다 → 첫 접속 대기 감소, 변경 이력 기록
    interval = int((cfg.get("history") or {}).get("interval_seconds") or core.SERVICE.cache.ttl)
    core.VERSIONS = VersionAnalyzer(core.SERVICE, {**cfg, "cve": {"enabled": False}} if demo else cfg, "data")

    def _warm_versions():
        try:
            versions.version_result()
        except Exception:  # noqa: BLE001
            pass
    network._net_load()
    # 전체 조회가 끝날 때마다: 접속 검사(한 번이라도 실행한 경우) · 보안취약점 분석을 백그라운드로 갱신
    def _warm_status():  # 대시보드 '서버 상태' 카드: 전체 조회가 끝날 때마다 백그라운드로 갱신
        try:
            core.SERVICE.server_status(max_age=0)
        except Exception:  # noqa: BLE001
            pass
    core.SERVICE.after_refresh = [lambda: network.NET_RAW and network._net_bg(), _warm_versions,
                                  lambda: threading.Thread(target=_warm_status, name="warm-server-status", daemon=True).start()]
    if not demo:  # 인벤토리 '오류' 링크 건수를 미리 조회
        core.SERVICE.after_refresh.append(lambda: threading.Thread(target=inventory.warm_db_log_errors, name="warm-db-log-errors",
                                                                   daemon=True).start())
    # Slack 알림: 사이트에서 켜고 끌 수 있으므로 항상 만들고, 수집 후 그때의 설정으로 실행
    # 데모: 설정 화면만 (보내지 않음, 기록은 data/demo/ 에 따로)
    if demo:
        def _no_send(url, payload):
            raise SlackError("데모 모드에서는 Slack 으로 보내지 않습니다")
        core.NOTIFIER = Notifier(cfg, os.path.join("data", "demo"), cfg.get("site_name"), sender=_no_send)
    else:
        core.NOTIFIER = Notifier(cfg, "data", cfg.get("site_name"))
        core.SERVICE.after_refresh.append(
            lambda: core.NOTIFIER.enabled and core.NOTIFIER.run(core.SERVICE.snapshot(), core.SERVICE.history))
        # 지표 임계값: 수집과 별도로 점검 주기마다 (CloudWatch)
        core.NOTIFIER.start_metric_loop(lambda: core.SERVICE.snapshot(), lambda name: core.SERVICE._acct(name))
    # 알림 'DB 로그 오류': 인벤토리 '오류' 링크와 같은 조회 결과(캐시)를 함께 씀
    core.NOTIFIER.db_log_source = inventory.db_log_error_summary
    # 임직원 (HR API · Slack 프로필): 설정에 people 이 있을 때만. 데모는 가짜 HR · Slack 응답으로 바로 한 번 조회
    if demo:
        from ..demo import FakeHr, FakeSlack
        core.PEOPLE = Directory(cfg, os.path.join("data", "demo"), client_factory=FakeSlack, hr_client_factory=FakeHr)
        core.PEOPLE.sync()
    else:
        core.PEOPLE = Directory(cfg, "data")
        if core.PEOPLE.enabled and (core.PEOPLE.token or core.PEOPLE.hr_on):
            core.PEOPLE.start_loop()
    core.SERVICE.start_collector(interval)
    return app


__all__ = ["app", "create_app", "svc"]
