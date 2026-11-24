"""Slack Incoming Webhook 전송.

웹훅 주소는 비밀값이므로 환경변수로만 받고, 오류 메시지 · 로그에 주소를 남기지 않는다.
메시지 하나에 여러 알림을 심각도 순으로 묶고, 너무 많으면 '외 N건' 으로 줄인다.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

ICON = {"bad": "🔴", "warn": "🟠", "info": "🔵", "resolved": "✅"}
WHY = {"new": "", "changed": "상태 변경", "repeat": "계속됨", "resolved": "해소"}


class SlackError(Exception):
    pass


def _esc(s) -> str:
    """Slack mrkdwn 에서 특수 문자 (& < >) 이스케이프."""
    return str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _link(base_url: str, path: str, text: str) -> str:
    if not base_url:
        return _esc(text)
    return f"<{base_url.rstrip('/')}{path}|{_esc(text)}>"


def build_message(site: str, alerts: list[dict], resolved: list[dict], base_url: str = "", max_items: int = 20,
                  channel: str = "") -> dict:
    order = {"bad": 0, "warn": 1, "info": 2}
    items = sorted(alerts, key=lambda a: (order.get(a["severity"], 9), a["event"], a["title"]))
    lines = []
    for a in items[:max_items]:
        tag = " · ".join(x for x in (WHY.get(a.get("why", ""), ""), a.get("alert_name") or "") if x)  # 상태 · 알림 이름
        detail = "".join(f"\n> {_esc(x)}" for x in (a.get("detail") or "").splitlines()[:30] if x.strip())
        lines.append(f'{ICON.get(a["severity"], "•")} *{_link(base_url, a.get("path", "/"), a["title"])}*'
                     + (f"  _({tag})_" if tag else "") + (f'\n      {_esc(a["text"])}' if a.get("text") else "") + detail)
    for g in resolved[:max(0, max_items - len(lines))]:
        lines.append(f'{ICON["resolved"]} ~{_esc(g["title"])}~  _(해소)_')
    more = len(items) + len(resolved) - len(lines)
    if more > 0:
        lines.append(f"…외 {more}건 — " + _link(base_url, "/", "화면에서 보기"))
    n_bad = sum(1 for a in alerts if a["severity"] == "bad")
    head = f"{site} 알림 {len(alerts)}건" + (f" (심각 {n_bad})" if n_bad else "") + (f" · 해소 {len(resolved)}건" if resolved else "")
    text = head + "\n" + "\n".join(lines)
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": head[:150]}}]
    # 섹션 하나는 3000자 제한 → 나눠 담기
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 2900:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk}})
            chunk = ""
        chunk += line + "\n"
    if chunk:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk}})
    msg = {"text": text[:3000], "blocks": blocks[:50]}
    if channel:
        msg["channel"] = channel  # 웹훅에 따라 무시될 수 있음 (Slack 앱 웹훅은 만든 채널로 고정)
    return msg


def send(webhook_url: str, payload: dict, timeout: float = 10, retries: int = 1, sleep=time.sleep):
    """성공하면 None, 실패하면 SlackError (웹훅 주소는 메시지에 넣지 않음). 429 는 Retry-After 만큼 기다렸다 한 번 재시도."""
    if not webhook_url:
        raise SlackError("웹훅 주소가 없습니다 (환경변수 확인)")
    if not webhook_url.startswith("https://"):
        raise SlackError("웹훅 주소는 https:// 로 시작해야 합니다")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    for attempt in range(retries + 1):
        req = urllib.request.Request(webhook_url, data=data, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "dba-radar"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace").strip()
            if body and body != "ok":
                raise SlackError(f"Slack 응답: {body[:100]}")
            return None
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries:
                sleep(min(int(e.headers.get("Retry-After") or 1), 30))
                continue
            detail = e.read().decode("utf-8", "replace")[:100] if hasattr(e, "read") else ""
            raise SlackError(f"HTTP {e.code} {detail}".strip()) from None
        except urllib.error.URLError as e:
            raise SlackError(f"연결 실패: {type(e.reason).__name__}") from None
        except TimeoutError:
            raise SlackError("시간 초과") from None
    raise SlackError("재시도 후에도 실패")
