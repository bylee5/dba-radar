"""알림 설정 확인: python -m dbaradar.notify --test [--config config.yaml]

설정된 받는 곳(Slack 대상)마다 테스트 메시지를 한 번 보낸다 (웹훅 주소는 출력하지 않음).
"""
from __future__ import annotations

import argparse
import os
import sys

import yaml

from . import Notifier


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="DBA Radar 알림 테스트")
    ap.add_argument("--config", default=os.environ.get("DBARADAR_CONFIG", "config.yaml"))
    ap.add_argument("--test", action="store_true", help="각 Slack 경로로 테스트 메시지 보내기")
    args = ap.parse_args(argv)
    with open(args.config, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    n = Notifier(cfg)
    if not n.routes:
        print("notify.slack (받는 곳) 설정이 없습니다.")
        return 1
    if not args.test:
        for r in n.routes:
            names = [a.get("name") or a["id"] for a in n.alerts_for(r)]
            print(f"- {r.name}: 환경변수 {r.webhook_env} {'설정됨' if r.webhook else '없음'}, 알림 {len(names)}개 ({', '.join(names) or '-'})")
        return 0
    bad = 0
    for res in n.send_test():
        print(f"- {res['route']}: {'실패 — ' + res['error'] if res['error'] else '보냄'}")
        bad += bool(res["error"])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
