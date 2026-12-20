"""Optional Telegram alerts. Active only when TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import urllib.parse
from typing import Any, Callable, Dict, Iterable, Optional

from .binance_public import http_json

log = logging.getLogger(__name__)


def _format(event: str, fields: Dict[str, Any], tag: str) -> str:
    sym = fields.get("symbol", "")
    if event == "open":
        return (f"[{tag}] OPEN {fields['direction']} {sym} @ {fields['price']:.6g} "
                f"x{fields['leverage']} stop {fields['stop']:.6g}")
    if event == "closed":
        return f"[{tag}] CLOSED {sym} realized ${fields['realized']:.2f} ({fields['reason']})"
    rest = ", ".join(f"{k}={v}" for k, v in fields.items() if k != "symbol")
    return f"[{tag}] {event.upper()} {sym} {rest}".strip()


def _saved_settings() -> Dict[str, str]:
    """~/.amagent/telegram.env, written by deploy/set-telegram.sh (KEY=VALUE lines)."""
    path = os.path.expanduser("~/.amagent/telegram.env")
    out: Dict[str, str] = {}
    try:
        with open(path) as fh:
            for line in fh:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    out[k] = v
    except OSError:
        pass
    return out


def telegram_notifier(events: Iterable[str], tag: str) -> Optional[Callable[[str, Dict[str, Any]], None]]:
    saved = _saved_settings()
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or saved.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID") or saved.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return None
    wanted = set(events)
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    def send(event: str, fields: Dict[str, Any]) -> None:
        if event not in wanted:
            return
        body = urllib.parse.urlencode({"chat_id": chat, "text": _format(event, fields, tag)}).encode()
        try:
            http_json(url, method="POST", data=body, retries=1,
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        except Exception as exc:  # alerts must never break trading
            log.warning("telegram alert failed: %s", exc)

    return send


def send_text(text: str) -> bool:
    """Send a plain Telegram message if Telegram is set up. Never raises."""
    saved = _saved_settings()
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or saved.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID") or saved.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000]}).encode()
    try:
        http_json(f"https://api.telegram.org/bot{token}/sendMessage", method="POST", data=body,
                  retries=1, headers={"Content-Type": "application/x-www-form-urlencoded"})
        return True
    except Exception as exc:
        log.warning("telegram message failed: %s", exc)
        return False


def macos_notifier(events: Iterable[str], tag: str) -> Optional[Callable[[str, Dict[str, Any]], None]]:
    """Desktop notifications on macOS (no account needed)."""
    if sys.platform != "darwin":
        return None
    wanted = set(events)

    def send(event: str, fields: Dict[str, Any]) -> None:
        if event not in wanted:
            return
        text = _format(event, fields, tag).replace("\\", "").replace('"', "'")
        try:
            subprocess.run(["osascript", "-e",
                            f'display notification "{text}" with title "Trading agent" sound name "Glass"'],
                           timeout=10, check=False, capture_output=True)
        except Exception as exc:
            log.warning("macOS notification failed: %s", exc)

    return send


def build_notifier(alerts: Dict[str, Any], tag: str) -> Optional[Callable[[str, Dict[str, Any]], None]]:
    events = alerts.get("events", [])
    channels = [c for c in (telegram_notifier(events, tag),
                            macos_notifier(events, tag) if alerts.get("macos", True) else None) if c]
    if not channels:
        return None

    def send(event: str, fields: Dict[str, Any]) -> None:
        for c in channels:
            c(event, fields)

    return send
