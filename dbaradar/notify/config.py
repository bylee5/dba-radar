"""알림 설정: config.yaml 의 notify: + 사이트에서 저장한 설정(data/notify-settings.json).

사이트에서 저장한 설정이 있으면 그것을 쓰고(config.yaml 의 notify: 를 통째로 대신), 없으면 config.yaml 값을 쓴다.
config.yaml 은 사람이 관리하는 파일이라 프로그램이 고쳐 쓰지 않는다.
웹훅 주소는 비밀값이므로 설정에는 환경변수 '이름' 만 저장한다.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

from .alerts import EVENTS, SEVERITY_RANK

SETTINGS_FILE = "notify-settings.json"
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
EVENT_TEXT = {"changes": "DB 변경 (신규 · 삭제 · 중요 설정)", "replication": "데이터 복제 오류 · 중지 · 지연",
              "checks": "권장사항 점검", "collect_errors": "조회 실패 (권한 · 자격증명)"}
SEVERITY_TEXT = {"info": "정보 이상 (전부)", "warn": "주의 이상", "bad": "심각만"}
DEFAULTS = {"base_url": "", "repeat_hours": 24, "resolved": True, "quiet_hours": "", "max_items": 20, "slack": []}


def settings_path(data_dir: str) -> str:
    return os.path.join(data_dir, SETTINGS_FILE)


def load(config_notify: dict | None, data_dir: str) -> tuple[dict, str]:
    """(유효한 notify 설정, 출처: 'site' | 'config' | 'none')."""
    try:
        with open(settings_path(data_dir), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("notify"), dict):
            return {**DEFAULTS, **d["notify"]}, "site"
    except (OSError, ValueError):
        pass
    if config_notify:
        return {**DEFAULTS, **config_notify}, "config"
    return dict(DEFAULTS), "none"


def save(conf: dict, data_dir: str, by: str = "") -> None:
    os.makedirs(data_dir, exist_ok=True)
    path = settings_path(data_dir)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"notify": conf, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "updated_by": by}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def remove(data_dir: str) -> bool:
    """사이트 설정 삭제 → config.yaml 값으로 돌아감."""
    try:
        os.remove(settings_path(data_dir))
        return True
    except OSError:
        return False


def meta(data_dir: str) -> dict:
    try:
        with open(settings_path(data_dir), encoding="utf-8") as f:
            d = json.load(f)
        return {"updated_at": d.get("updated_at"), "updated_by": d.get("updated_by", "")}
    except (OSError, ValueError):
        return {}


def from_form(form) -> tuple[dict, list[str]]:
    """화면 입력(request.form 같은 MultiDict) → (설정, 오류 목록). 오류가 있으면 저장하지 않는다."""
    errors: list[str] = []
    get = lambda k, d="": (form.get(k) or d).strip()  # noqa: E731

    base_url = get("base_url").rstrip("/")
    if base_url and not re.match(r"^https?://[^\s/]+", base_url):
        errors.append("사이트 주소는 http:// 또는 https:// 로 시작해야 합니다.")
    try:
        repeat = float(get("repeat_hours", "24"))
        if not 0 <= repeat <= 24 * 30:
            raise ValueError
    except ValueError:
        errors.append("반복 주기는 0 ~ 720 시간 사이 숫자여야 합니다 (0 = 다시 보내지 않음).")
        repeat = 24
    try:
        max_items = int(get("max_items", "20"))
        if not 1 <= max_items <= 50:
            raise ValueError
    except ValueError:
        errors.append("메시지당 최대 건수는 1 ~ 50 이어야 합니다.")
        max_items = 20
    qs, qe = get("quiet_start"), get("quiet_end")
    quiet = ""
    if qs or qe:
        if not (TIME_RE.match(qs) and TIME_RE.match(qe)) or qs == qe:
            errors.append("조용한 시간은 시작 · 끝을 모두 HH:MM 으로, 서로 다르게 입력하세요.")
        else:
            quiet = f"{qs}-{qe}"

    routes, names = [], set()
    idx = sorted({int(m.group(1)) for k in form.keys() if (m := re.match(r"^r(\d+)_name$", k))})
    for i in idx:
        p = f"r{i}_"
        name = get(p + "name")
        if form.get(p + "delete") or not name:
            continue
        env = get(p + "webhook_env", "SLACK_WEBHOOK_URL")
        events = [e for e in EVENTS if form.get(p + "ev_" + e)]
        sev = get(p + "min_severity", "warn")
        accounts = [a.strip() for a in get(p + "accounts", "*").replace("\n", ",").split(",") if a.strip()] or ["*"]
        label = f"경로 '{name}'"
        if not NAME_RE.match(name):
            errors.append(f"{label}: 이름은 영문 · 숫자 · _ . - 만 (40자 이내).")
        elif name in names:
            errors.append(f"{label}: 같은 이름이 이미 있습니다.")
        names.add(name)
        if env.lower().startswith(("http:", "https:")) or "hooks.slack.com" in env:
            errors.append(f"{label}: 웹훅 주소를 직접 넣지 마세요. 주소는 서버 환경변수에 넣고 여기에는 환경변수 이름만 입력합니다.")
            env = ""  # 비밀값을 오류 화면의 입력칸에 되돌려 보여주지 않음
        elif not ENV_RE.match(env):
            errors.append(f"{label}: 환경변수 이름은 영문 · 숫자 · _ 만 (예: SLACK_WEBHOOK_URL).")
        if not events:
            errors.append(f"{label}: 알릴 종류를 하나 이상 고르세요.")
        if sev not in SEVERITY_RANK:
            errors.append(f"{label}: 심각도 값이 올바르지 않습니다.")
        routes.append({"name": name, "webhook_env": env, "events": events, "min_severity": sev, "accounts": accounts,
                       "enabled": bool(form.get(p + "enabled"))})
    conf = {"base_url": base_url, "repeat_hours": repeat, "resolved": bool(form.get("resolved")), "quiet_hours": quiet,
            "max_items": max_items, "slack": routes}
    return conf, errors
