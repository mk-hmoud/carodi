"""The one place that talks to the Telegram Bot API.

The bot token is part of every request URL, so this module never lets a URL
escape: errors carry the method and status only.
"""

from __future__ import annotations

import time

import httpx

API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    def __init__(self, method: str, status: int, detail: str = ""):
        super().__init__(f"telegram {method} failed: HTTP {status} {detail}".strip())
        self.status = status


def call(token: str, method: str, payload: dict | None = None, timeout: float = 30.0) -> dict:
    """Call a Bot API method. Waits out one rate limit, then raises."""
    with httpx.Client(timeout=timeout) as client:
        for attempt in (1, 2):
            r = client.post(API.format(token=token, method=method), json=payload or {})
            try:
                body = r.json()
            except ValueError:
                body = {}
            if r.status_code == 429 and attempt == 1:
                time.sleep(min(int((body.get("parameters") or {}).get("retry_after", 1)), 60))
                continue
            break
    if r.status_code >= 400:
        raise TelegramError(method, r.status_code, str(body.get("description", ""))[:200])
    return body
