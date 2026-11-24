"""알림 설정: config.yaml 의 notify: + 사이트에서 저장한 설정(data/notify-settings.json).

사이트에서 저장한 설정이 있으면 그것을 쓰고(config.yaml 의 notify: 를 통째로 대신), 없으면 config.yaml 값을 쓴다.
config.yaml 은 사람이 관리하는 파일이라 프로그램이 고쳐 쓰지 않는다.
웹훅 주소는 비밀값이므로 설정에는 환경변수 '이름' 만 저장한다.

설정 모양
  notify:
    base_url, repeat_hours, resolved, quiet_hours, max_items     # 공통 (알림별로 따로 정하지 않으면 이 값)
    metric_interval_minutes, metric_logs: {enabled, lines, mask} # 지표 점검 주기 · 지표 알림에 로그 첨부
    slack: [{name, webhook_env, channel, enabled}]               # 받는 곳 (Slack 대상)
    alerts: [                                                    # 사용자가 만든 알림
      {id, name, enabled, source: metric, metric, op, threshold, minutes, severity,
       kinds, accounts, destinations, repeat_hours?, resolved?, quiet_hours?},
      {id, name, enabled, source: data, topic, options: {..}, min_severity,
       kinds, accounts, destinations, repeat_hours?, resolved?, quiet_hours?}]
예전 모양(경로마다 events · min_severity, rules, event_policies)은 읽을 때 알림 목록으로 바꾼다 (migrate).
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

from . import catalog
from .alerts import SEVERITY_RANK
from .dedup import REPEAT_CHOICES
from .metrics import METRICS

SETTINGS_FILE = "notify-settings.json"
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ALERT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CHANNEL_RE = re.compile(r"^[#@]?[a-z0-9_.\-]{1,80}$", re.I)
METRIC_INTERVALS = [1, 5, 10, 15, 30, 60]       # 지표 점검 주기 (분)
METRIC_WINDOWS = [5, 10, 15, 30, 60]            # 평균 낼 기간 (분)
LOG_LINES = [3, 5, 10, 20]                       # 지표 알림에 붙일 로그 줄 수 (오류 · 슬로 쿼리 각각)
SEVERITY_TEXT = {"info": "정보 이상 (전부)", "warn": "주의 이상", "bad": "심각만"}
DEFAULTS = {"base_url": "", "repeat_hours": 24, "resolved": True, "quiet_hours": "", "max_items": 20, "slack": [],
            "alerts": [], "metric_interval_minutes": 10}
# 예전 '알릴 종류' → 데이터 수집 항목
LEGACY_EVENTS = {"changes": ("inventory", "db_config", "domain"), "replication": ("replication",),
                 "checks": ("recommendations",), "collect_errors": ("collect_errors",)}
LEGACY_ALL = ("changes", "replication", "checks", "collect_errors", "metrics")


def settings_path(data_dir: str) -> str:
    return os.path.join(data_dir, SETTINGS_FILE)


# ---------------------------------------------------------------- 읽기 · 쓰기
def migrate(conf: dict) -> dict:
    """예전 설정(경로마다 알릴 종류 · 지표 규칙)을 알림 목록으로. 이미 alerts 가 있으면 그대로."""
    if "alerts" in conf:
        return conf
    routes = [r for r in conf.get("slack") or [] if isinstance(r, dict)]
    names = [r.get("name") or "default" for r in routes]
    alerts: list[dict] = []
    pols = conf.get("event_policies") or {}

    def accounts_of(rs):
        pats = [p for r in rs for p in (r.get("accounts") or ["*"])]
        return ["*"] if "*" in pats or not pats else sorted(set(pats))

    for ev, topics in LEGACY_EVENTS.items():
        rs = [r for r in routes if ev in (r.get("events") or LEGACY_ALL)]
        if not rs:
            continue
        sev = min((r.get("min_severity") or "warn" for r in rs), key=lambda s: SEVERITY_RANK.get(s, 1))
        for t in topics:
            alerts.append({"id": t, "name": catalog.DATA_TOPICS[t]["name"], "enabled": True, "source": "data", "topic": t,
                           "options": {"sources": ["checks"]} if ev == "checks" else {}, "min_severity": sev,
                           "kinds": [], "accounts": accounts_of(rs), "destinations": [r.get("name") or "default" for r in rs],
                           **{k: v for k, v in (pols.get(ev) or {}).items() if k in ("repeat_hours", "resolved", "quiet_hours")}})
    mdests = [r.get("name") or "default" for r in routes if "metrics" in (r.get("events") or LEGACY_ALL)]
    for r in conf.get("rules") or []:
        if not isinstance(r, dict) or r.get("metric") not in METRICS:
            continue
        a = {k: r[k] for k in ("id", "name", "metric", "op", "threshold", "minutes", "kinds", "accounts", "severity",
                               "repeat_hours", "resolved", "quiet_hours") if k in r}
        alerts.append({**a, "source": "metric", "enabled": r.get("enabled", True) is not False, "destinations": mdests})
    seen: set = set()
    for a in alerts:   # id 중복 방지
        base = a.get("id") or "alert"
        i, aid = 1, base
        while aid in seen:
            i += 1
            aid = f"{base}-{i}"
        a["id"] = aid
        seen.add(aid)
    out = {k: v for k, v in conf.items() if k not in ("rules", "event_policies")}
    out["slack"] = [{"name": n, "webhook_env": r.get("webhook_env") or "SLACK_WEBHOOK_URL", "channel": r.get("channel") or "",
                     "enabled": r.get("enabled", True) is not False} for n, r in zip(names, routes)]
    out["alerts"] = alerts
    return out


def normalize(conf: dict) -> dict:
    return {**DEFAULTS, **migrate(dict(conf))}


def load(config_notify: dict | None, data_dir: str) -> tuple[dict, str]:
    """(유효한 notify 설정, 출처: 'site' | 'config' | 'none')."""
    try:
        with open(settings_path(data_dir), encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("notify"), dict):
            return normalize(d["notify"]), "site"
    except (OSError, ValueError):
        pass
    if config_notify:
        return normalize(config_notify), "config"
    return normalize({}), "none"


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


# ---------------------------------------------------------------- 화면 입력
def _getter(form):
    return lambda k, d="": (form.get(k) or d).strip()


def _choice(v: str, choices, cast, label: str, errors: list[str], default):
    try:
        x = cast(v)
        if x not in choices:
            raise ValueError
        return x
    except (TypeError, ValueError):
        errors.append(label)
        return default


def policy_from_form(form, prefix: str, label: str, errors: list[str]) -> dict:
    """알림별 정책 입력 → {repeat_hours?, resolved?, quiet_hours?} (공통 따름 항목은 빠짐)."""
    get = _getter(form)
    out = {}
    rep = get(prefix + "repeat")
    if rep:
        out["repeat_hours"] = _choice(rep, [c for c, _ in REPEAT_CHOICES], float, f"{label}: 반복 주기는 목록에서 고르세요.",
                                      errors, 24)
    res = get(prefix + "resolved")
    if res in ("1", "0"):
        out["resolved"] = res == "1"
    mode = get(prefix + "quiet") or "inherit"
    if mode == "none":
        out["quiet_hours"] = ""
    elif mode == "custom":
        qs, qe = get(prefix + "qs"), get(prefix + "qe")
        if not (TIME_RE.match(qs) and TIME_RE.match(qe)) or qs == qe:
            errors.append(f"{label}: 조용한 시간은 시작 · 끝을 모두 HH:MM 으로, 서로 다르게 입력하세요.")
        else:
            out["quiet_hours"] = f"{qs}-{qe}"
    return out


def _accounts(v: str) -> list[str]:
    return [a.strip() for a in (v or "*").replace("\n", ",").split(",") if a.strip()] or ["*"]


def new_id(conf: dict, base: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]", "", base)[:30] or "alert"
    ids = {a.get("id") for a in conf.get("alerts") or []}
    i, aid = 1, base
    while aid in ids:
        i += 1
        aid = f"{base}-{i}"
    return aid


def alert_from_form(form, conf: dict) -> tuple[dict, list[str]]:
    """알림 만들기 · 고치기 화면 입력 → (알림, 오류 목록). id 가 있으면 고치기."""
    get = _getter(form)
    errors: list[str] = []
    aid = get("id")
    existing = next((a for a in conf.get("alerts") or [] if a.get("id") == aid), None) if aid else None
    if aid and existing is None:
        errors.append("고치려는 알림을 찾지 못했습니다 (다른 곳에서 지웠을 수 있음).")
    source, _, key = get("item").partition(":")
    a: dict = {"id": aid, "enabled": bool(form.get("enabled")), "source": source}
    if source == "metric" and key in METRICS:
        m = METRICS[key]
        a["metric"] = key
        a["op"] = get("op", m["op"]) if get("op", m["op"]) in (">=", "<=") else m["op"]
        try:
            a["threshold"] = float(get("threshold"))
            if a["threshold"] < 0 or (m["unit"] == "%" and a["threshold"] > 100):
                raise ValueError
        except ValueError:
            errors.append("임계값은 0 이상 숫자로 입력하세요 (% 지표는 100 이하).")
            a["threshold"] = get("threshold")
        a["minutes"] = _choice(get("minutes", "10"), METRIC_WINDOWS, int, "평균 기간은 목록에서 고르세요.", errors, 10)
        a["severity"] = get("severity", "warn") if get("severity", "warn") in SEVERITY_RANK else "warn"
    elif source == "data" and key in catalog.DATA_TOPICS:
        t = catalog.DATA_TOPICS[key]
        a["topic"] = key
        opts = {}
        for name, (label, choices, _) in (t.get("options") or {}).items():
            valid = [v for v, _ in choices]
            vals = [v for v in form.getlist("opt_" + name) if v in valid]
            if not vals and name not in ("categories", "scope"):   # 비우면 '전부' 인 선택
                errors.append(f"{label}: 하나 이상 고르세요.")
            opts[name] = vals
        for name, (label, choices, default) in (t.get("select") or {}).items():
            v = get("opt_" + name, default)
            if v not in [c for c, _ in choices]:
                errors.append(f"{label}: 목록에서 고르세요.")
                v = default
            opts[name] = v
        a["options"] = opts
        a["min_severity"] = get("min_severity", "info") if get("min_severity", "info") in SEVERITY_RANK else "info"
    else:
        errors.append("알릴 항목(지표 또는 데이터 수집 항목)을 고르세요.")
        a["source"] = ""
    allowed = catalog.kinds_for(a)
    a["kinds"] = [k for k in allowed if form.get("kind_" + k)] if allowed else []
    if allowed and len(a["kinds"]) == len(allowed):
        a["kinds"] = []   # 전부 = 필터 없음 (새 유형이 생겨도 포함)
    a["accounts"] = _accounts(get("accounts", "*"))
    dests = [r.get("name") for r in conf.get("slack") or []]
    a["destinations"] = [d for d in form.getlist("dest") if d in dests]
    if dests and not a["destinations"]:
        errors.append("받는 곳(Slack 대상)을 하나 이상 고르세요.")
    name = get("name")[:60]
    a["name"] = name or (catalog.default_name(a) if not errors or a.get("source") else "")
    a.update(policy_from_form(form, "p_", "반복 · 해소 · 조용한 시간", errors))
    if not aid:
        base = a.get("metric") or a.get("topic") or "alert"
        if a.get("source") == "metric" and isinstance(a.get("threshold"), float):
            base += str(int(a["threshold"]))
        a["id"] = new_id(conf, base)
    if not ALERT_ID_RE.match(a["id"]):
        errors.append("알림 ID 가 올바르지 않습니다.")
    return a, errors


def upsert_alert(conf: dict, alert: dict) -> dict:
    alerts = [dict(x) for x in conf.get("alerts") or []]
    for i, x in enumerate(alerts):
        if x.get("id") == alert["id"]:
            alerts[i] = alert
            break
    else:
        alerts.append(alert)
    return {**conf, "alerts": alerts}


def delete_alert(conf: dict, aid: str) -> tuple[dict, bool]:
    alerts = [x for x in conf.get("alerts") or [] if x.get("id") != aid]
    return {**conf, "alerts": alerts}, len(alerts) != len(conf.get("alerts") or [])


def toggle_alert(conf: dict, aid: str, on: bool) -> tuple[dict, bool]:
    found = False
    alerts = []
    for x in conf.get("alerts") or []:
        if x.get("id") == aid:
            x = {**x, "enabled": on}
            found = True
        alerts.append(x)
    return {**conf, "alerts": alerts}, found


def destinations_from_form(form, conf: dict) -> tuple[dict, list[str]]:
    """Slack 대상 표 → (새 설정, 오류). 지우거나 이름을 바꾼 대상은 알림의 받는 곳에서도 정리."""
    get = _getter(form)
    errors: list[str] = []
    routes, names, rename = [], set(), {}
    idx = sorted({int(m.group(1)) for k in form.keys() if (m := re.match(r"^r(\d+)_name$", k))})
    for i in idx:
        p = f"r{i}_"
        name, old = get(p + "name"), get(p + "old")
        if form.get(p + "delete") or not name:
            continue
        env = get(p + "webhook_env", "SLACK_WEBHOOK_URL")
        channel = get(p + "channel")
        label = f"Slack 대상 '{name}'"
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
        if channel and not CHANNEL_RE.match(channel):
            errors.append(f"{label}: 채널은 #채널이름 형식 (영문 소문자 · 숫자 · - _ .).")
        if old and old != name:
            rename[old] = name
        routes.append({"name": name, "webhook_env": env, "channel": channel, "enabled": bool(form.get(p + "enabled"))})
    alerts = []
    for a in conf.get("alerts") or []:
        ds = [rename.get(d, d) for d in a.get("destinations") or []]
        alerts.append({**a, "destinations": [d for d in ds if d in names]})
    return {**conf, "slack": routes, "alerts": alerts}, errors


def common_from_form(form, conf: dict) -> tuple[dict, list[str]]:
    """공통 설정 (사이트 주소 · 반복 주기 · 해소 · 조용한 시간 · 최대 건수 · 지표 점검 주기 · 로그 첨부)."""
    get = _getter(form)
    errors: list[str] = []
    base_url = get("base_url").rstrip("/")
    if base_url and not re.match(r"^https?://[^\s/]+", base_url):
        errors.append("사이트 주소는 http:// 또는 https:// 로 시작해야 합니다.")
    repeat = _choice(get("repeat_hours", "24"), [c for c, _ in REPEAT_CHOICES], float, "반복 주기는 목록에서 고르세요.", errors, 24)
    interval = _choice(get("metric_interval_minutes", "10"), METRIC_INTERVALS, int, "지표 점검 주기는 목록에서 고르세요.", errors, 10)
    max_items = _choice(get("max_items", "20"), range(1, 51), int, "메시지당 최대 건수는 1 ~ 50 이어야 합니다.", errors, 20)
    qs, qe = get("quiet_start"), get("quiet_end")
    quiet = ""
    if qs or qe:
        if not (TIME_RE.match(qs) and TIME_RE.match(qe)) or qs == qe:
            errors.append("조용한 시간은 시작 · 끝을 모두 HH:MM 으로, 서로 다르게 입력하세요.")
        else:
            quiet = f"{qs}-{qe}"
    lines = _choice(get("metric_logs_lines", "5"), LOG_LINES, int, "첨부할 로그 줄 수는 목록에서 고르세요.", errors, 5)
    return {**conf, "base_url": base_url, "repeat_hours": repeat, "resolved": bool(form.get("resolved")),
            "quiet_hours": quiet, "max_items": max_items, "metric_interval_minutes": interval,
            "metric_logs": {"enabled": bool(form.get("metric_logs_enabled")), "lines": lines,
                            "mask": bool(form.get("metric_logs_mask"))}}, errors
