"""템플릿 필터 · 전역 함수 (날짜 · 크기 · 상태 색 · 통일 용어 · 쿼리스트링)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import urlencode

from flask import request
from markupsafe import Markup, escape

from .. import terms
from . import core
from .core import app


@app.template_filter("dt")
def f_dt(v):
    if not v:
        return "-"
    if isinstance(v, str):
        return v
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.astimezone(core.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")


@app.template_filter("dt_epoch")
def f_dt_epoch(v):
    """epoch 초(숫자) 또는 ISO 문자열 → 표시 시간대 'YYYY-MM-DD HH:MM'."""
    if v in (None, ""):
        return "-"
    try:
        d = datetime.fromtimestamp(float(v), timezone.utc) if isinstance(v, (int, float)) else datetime.fromisoformat(str(v))
    except (ValueError, OSError):
        return str(v)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(core.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M")


@app.template_filter("dur")
def f_dur(sec):
    """초 → '90초' / '10분' / '1시간' / '1시간 30분' / '2일'."""
    if sec is None:
        return "-"
    sec = int(sec)
    if sec < 60:
        return f"{sec}초"
    if sec < 3600:
        return f"{sec // 60}분"
    if sec < 86400:
        h, m = divmod(sec // 60, 60)
        return f"{h}시간" + (f" {m}분" if m else "")
    return f"{sec // 86400}일"


@app.template_global("now")
def g_now():
    return datetime.now(timezone.utc)


@app.template_filter("ago")
def f_ago(ts):
    if not ts:
        return "-"
    if isinstance(ts, datetime):
        ts = ts.timestamp()
    sec = int(datetime.now().timestamp() - ts)
    return f"{sec}초 전" if sec < 60 else f"{sec // 60}분 전" if sec < 3600 else f"{sec // 3600}시간 전"


@app.template_filter("bytes")
def f_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "-"


@app.template_filter("group_errors")
def f_group_errors(errors):
    """화면 표시용: 권한 없음 오류는 계정 × 대상(데이터셋)별 한 줄로 묶고 리전 수를 표시."""
    out, grouped = [], {}
    for e in errors:
        msg = e["error"]
        if "AccessDenied" in msg or "CachedDenied" in msg or "not authorized" in msg:
            g = grouped.get((e["account"], e["dataset"]))
            if g is None:
                g = grouped[(e["account"], e["dataset"])] = {**e, "regions": []}
                out.append(g)
            g["regions"].append(e["region"])
            if "CachedDenied" in g["error"] and "CachedDenied" not in msg:
                g["error"] = msg  # 원래 AccessDenied 메시지를 우선 표시
        else:
            out.append({**e, "regions": [e["region"]]})
    for g in out:
        g["region"] = g["regions"][0] if len(g["regions"]) == 1 else f'{len(g["regions"])}개 리전'
    return out


@app.template_filter("yn")
def f_yn(v):
    return "-" if v is None else ("예" if v else "아니오")


@app.template_filter("retention")
def f_retention(days):
    if not days:
        return "무기한"
    if days % 365 == 0:
        return f"{days // 365}년 ({days}일)"
    if days >= 30 and days % 30 == 0:
        return f"{days // 30}개월 ({days}일)"
    return f"{days}일"


@app.template_filter("tojson_pretty")
def f_json(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return v
    return json.dumps(v, indent=2, ensure_ascii=False, default=str)


@app.template_global()
def term(key, label=None, cls=""):
    """통일 용어 표시 — 마우스를 올리면 클라우드별 원래 용어 (dbaradar/terms.py)."""
    text = label or terms.term_text(key)
    title = terms.term_title(key)
    if not title:
        return escape(text)
    return Markup(f'<span class="term {escape(cls)}" title="{escape(title)}">{escape(text)}</span>')


@app.template_global()
def term_plain(key):
    return terms.term_text(key)


@app.template_global()
def status_text(status):
    return terms.status_text(status)


@app.template_global()
def cloud_of(row):
    return terms.cloud_of(row)


@app.template_global()
def qs(**overrides):
    """현재 쿼리스트링에 값을 덮어써서 반환 (계정/리전 필터 유지용)."""
    args = {k: request.args.getlist(k) for k in request.args if k != "ok"}  # ok: 한 번 보여 주는 안내 문구 (링크로 넘기지 않음)
    for k, v in overrides.items():
        if v is None:
            args.pop(k, None)
        else:
            args[k] = v if isinstance(v, list) else [v]
    return urlencode(args, doseq=True)


DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


DAYS_KO = {"mon": "월", "tue": "화", "wed": "수", "thu": "목", "fri": "금", "sat": "토", "sun": "일"}


@app.template_filter("window")
def f_window(w):
    """AWS 창(UTC) 'fri:16:16-fri:16:46' / '20:00-22:00' → 표시 시간대(기본 KST)."""
    if not w:
        return "-"
    off = core.DISPLAY_TZ.utcoffset(None).total_seconds() / 60

    def conv(part):
        bits = part.split(":")
        day = bits[0] if len(bits) == 3 else None
        h, m = int(bits[-2]), int(bits[-1])
        total = (DAYS.index(day) * 1440 if day else 0) + h * 60 + m + off
        if day:
            total %= 7 * 1440
            return f"{DAYS_KO[DAYS[int(total // 1440)]]} {int(total % 1440 // 60):02d}:{int(total % 60):02d}"
        total %= 1440
        return f"{int(total // 60):02d}:{int(total % 60):02d}"
    try:
        a, b = w.split("-")
        return f"{conv(a)} ~ {conv(b)}"
    except (ValueError, IndexError):
        return w


@app.template_filter("md")
def f_md(text):
    """AWS 권장사항 설명의 간단한 마크다운(**굵게**) 제거."""
    return (text or "").replace("**", "")


@app.template_global()
def mfmt(v, unit):
    """메트릭 값 포맷 (charts.js 의 fmt 와 동일 규칙)."""
    if v is None:
        return "-"
    def human(x, base, units):
        i = 0
        while abs(x) >= base and i < len(units) - 1:
            x /= base
            i += 1
        return f"{x:.0f}" if abs(x) >= 100 else f"{x:.1f}" if abs(x) >= 10 else f"{x:.2f}", units[i]
    if unit == "%":
        return f"{v:.1f}%"
    if unit in ("bytes", "bytes/s"):
        n, u = human(v, 1024, ["B", "KiB", "MiB", "GiB", "TiB"])
        return f"{n} {u}" + ("/s" if unit == "bytes/s" else "")
    if unit == "count/s":
        n, u = human(v, 1000, ["", "K", "M"])
        return f"{n}{u}/s"
    n, u = human(v, 1000, ["", "K", "M", "B"])
    return f"{n}{u}"


@app.template_global()
def days_until(dt):
    if not dt:
        return None
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - datetime.now(timezone.utc)).days


@app.template_global()
def status_class(status):
    return terms.status_level(status)
