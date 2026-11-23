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
from .dedup import REPEAT_CHOICES
from .metrics import DEFAULT_RULES, METRICS, TARGET_KINDS
from .policy import form_id

SETTINGS_FILE = "notify-settings.json"
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
EVENT_TEXT = {"changes": "DB 변경 (신규 · 삭제 · 중요 설정)", "replication": "데이터 복제 오류 · 중지 · 지연 (오류 내용 포함)",
              "checks": "권장사항 점검", "collect_errors": "조회 실패 (권한 · 자격증명)",
              "metrics": "지표 임계값 (CPU · 메모리 · 디스크 · IOPS · 네트워크)"}
METRIC_INTERVALS = [1, 5, 10, 15, 30, 60]       # 지표 점검 주기 (분)
METRIC_WINDOWS = [5, 10, 15, 30, 60]            # 평균 낼 기간 (분)
LOG_LINES = [3, 5, 10, 20]                       # 지표 알림에 붙일 로그 줄 수 (오류 · 슬로 쿼리 각각)
RULE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,30}$")
CHANNEL_RE = re.compile(r"^[#@]?[a-z0-9_.\-]{1,80}$", re.I)
SEVERITY_TEXT = {"info": "정보 이상 (전부)", "warn": "주의 이상", "bad": "심각만"}
DEFAULTS = {"base_url": "", "repeat_hours": 24, "resolved": True, "quiet_hours": "", "max_items": 20, "slack": [],
            "metric_interval_minutes": 10}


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


def policy_from_form(form, pid: str, label: str, errors: list[str]) -> dict:
    """알림별 정책 입력 → {repeat_hours?, resolved?, quiet_hours?} (공통 따름 항목은 빠짐)."""
    f = form_id(pid)
    get = lambda k: (form.get(f"p_{f}_{k}") or "").strip()  # noqa: E731
    out = {}
    rep = get("repeat")
    if rep:
        try:
            v = float(rep)
            if v not in [c for c, _ in REPEAT_CHOICES]:
                raise ValueError
            out["repeat_hours"] = v
        except ValueError:
            errors.append(f"{label}: 반복 주기는 목록에서 고르세요.")
    res = get("resolved")
    if res in ("1", "0"):
        out["resolved"] = res == "1"
    mode = get("quiet") or "inherit"
    if mode == "none":
        out["quiet_hours"] = ""
    elif mode == "custom":
        qs, qe = get("qs"), get("qe")
        if not (TIME_RE.match(qs) and TIME_RE.match(qe)) or qs == qe:
            errors.append(f"{label}: 조용한 시간은 시작 · 끝을 모두 HH:MM 으로, 서로 다르게 입력하세요.")
        else:
            out["quiet_hours"] = f"{qs}-{qe}"
    return out


def from_form(form) -> tuple[dict, list[str]]:
    """화면 입력(request.form 같은 MultiDict) → (설정, 오류 목록). 오류가 있으면 저장하지 않는다."""
    errors: list[str] = []
    get = lambda k, d="": (form.get(k) or d).strip()  # noqa: E731

    base_url = get("base_url").rstrip("/")
    if base_url and not re.match(r"^https?://[^\s/]+", base_url):
        errors.append("사이트 주소는 http:// 또는 https:// 로 시작해야 합니다.")
    try:
        repeat = float(get("repeat_hours", "24"))
        if repeat not in [c for c, _ in REPEAT_CHOICES]:
            raise ValueError
    except ValueError:
        errors.append("반복 주기는 목록에서 고르세요.")
        repeat = 24
    try:
        interval = int(get("metric_interval_minutes", "10"))
        if interval not in METRIC_INTERVALS:
            raise ValueError
    except ValueError:
        errors.append("지표 점검 주기는 목록에서 고르세요.")
        interval = 10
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
        channel = get(p + "channel")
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
        if channel and not CHANNEL_RE.match(channel):
            errors.append(f"{label}: 채널은 #채널이름 형식 (영문 소문자 · 숫자 · - _ .).")
        if sev not in SEVERITY_RANK:
            errors.append(f"{label}: 심각도 값이 올바르지 않습니다.")
        routes.append({"name": name, "webhook_env": env, "channel": channel, "events": events, "min_severity": sev,
                       "accounts": accounts, "enabled": bool(form.get(p + "enabled"))})

    rules, rule_ids = [], set()
    ridx = sorted({int(m.group(1)) for k in form.keys() if (m := re.match(r"^m(\d+)_metric$", k))})
    for i in ridx:
        p = f"m{i}_"
        metric = get(p + "metric")
        name = get(p + "name")
        thr = get(p + "threshold")
        if form.get(p + "delete") or (not name and not thr):
            continue
        rid = get(p + "id") or re.sub(r"[^A-Za-z0-9_-]", "", f"{metric}{thr}")[:30] or f"r{i}"
        while rid in rule_ids:
            rid = (rid + "x")[:30]
        label = f"규칙 '{name or rid}'"
        if metric not in METRICS:
            errors.append(f"{label}: 지표를 고르세요.")
            continue
        try:
            threshold = float(thr)
            if threshold < 0 or (METRICS[metric]["unit"] == "%" and threshold > 100):
                raise ValueError
        except ValueError:
            errors.append(f"{label}: 임계값은 0 이상 숫자 (% 지표는 100 이하).")
            threshold = 0
        try:
            minutes = int(get(p + "minutes", "10"))
            if minutes not in METRIC_WINDOWS:
                raise ValueError
        except ValueError:
            errors.append(f"{label}: 평균 기간은 목록에서 고르세요.")
            minutes = 10
        op = get(p + "op", METRICS[metric]["op"])
        if op not in (">=", "<="):
            errors.append(f"{label}: 조건이 올바르지 않습니다.")
        kinds = [k for k in TARGET_KINDS if form.get(p + "kind_" + k)] or list(TARGET_KINDS)
        sev = get(p + "severity", "warn")
        if sev not in ("info", "warn", "bad"):
            errors.append(f"{label}: 심각도 값이 올바르지 않습니다.")
        if not RULE_ID_RE.match(rid):
            errors.append(f"{label}: 규칙 ID 는 영문 · 숫자 · - _ 만.")
        rule_ids.add(rid)
        accounts = [a.strip() for a in get(p + "accounts", "*").split(",") if a.strip()] or ["*"]
        rule = {"id": rid, "name": name or f'{METRICS[metric]["name"]} {op} {thr}', "metric": metric, "op": op,
                "threshold": threshold, "minutes": minutes, "kinds": kinds, "accounts": accounts,
                "severity": sev, "enabled": bool(form.get(p + "enabled"))}
        rule.update(policy_from_form(form, f"rule:{rid}", label, errors))   # 규칙별 반복 · 해소 · 조용한 시간
        rules.append(rule)
    event_policies = {}
    for ev in EVENTS:
        if ev == "metrics":
            continue
        pol = policy_from_form(form, f"event:{ev}", f"알림 '{EVENT_TEXT[ev].split(' (')[0]}'", errors)
        if pol:
            event_policies[ev] = pol
    try:
        log_lines = int(get("metric_logs_lines", "5"))
        if log_lines not in LOG_LINES:
            raise ValueError
    except ValueError:
        errors.append("첨부할 로그 줄 수는 목록에서 고르세요.")
        log_lines = 5
    metric_logs = {"enabled": bool(form.get("metric_logs_enabled")), "lines": log_lines,
                   "mask": bool(form.get("metric_logs_mask"))}
    conf = {"base_url": base_url, "repeat_hours": repeat, "resolved": bool(form.get("resolved")), "quiet_hours": quiet,
            "max_items": max_items, "metric_interval_minutes": interval, "slack": routes, "rules": rules,
            "metric_logs": metric_logs, "event_policies": event_policies}
    return conf, errors


def rules_of(conf: dict) -> list[dict]:
    """화면 표시용 규칙 목록 (설정에 rules 가 없으면 기본 규칙)."""
    return conf["rules"] if conf.get("rules") is not None else [dict(r) for r in DEFAULT_RULES]
