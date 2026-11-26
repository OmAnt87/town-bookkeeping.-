"""Alert outputs: colored console line, terminal bell, optional Telegram message."""
from __future__ import annotations

import asyncio
import logging
import os
import sys

import httpx

from .engine import Signal

log = logging.getLogger(__name__)

_TTY = sys.stdout.isatty()
GREEN, RED, BOLD, RESET = ("\033[92m", "\033[91m", "\033[1m", "\033[0m") if _TTY else ("", "", "", "")


def format_signal(s: Signal) -> str:
    mins, secs = divmod(int(s.secs_left), 60)
    return (f"{s.asset} BUY {s.side.upper()} @ ${s.price:.3f} | fair {s.fair:.3f} | "
            f"edge {s.edge * 100:+.1f}c after {s.fee * 100:.0f}c fee | "
            f"spot {s.spot:,.2f} vs strike {s.strike:,.2f} | {mins}:{secs:02d} left | {s.ticker}")


class Alerter:
    def __init__(self, client: httpx.AsyncClient, bell: bool = True):
        self.client = client
        self.bell = bell and sys.stdout.isatty()
        self.tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        self.tg_chat = os.environ.get("TELEGRAM_CHAT_ID")

    def send(self, s: Signal) -> None:
        color = GREEN if s.side == "yes" else RED
        print(f"{BOLD}{color}>>> SIGNAL  {format_signal(s)}{RESET}" + ("\a" if self.bell else ""), flush=True)
        if self.tg_token and self.tg_chat:
            asyncio.create_task(self._telegram(format_signal(s)))

    async def _telegram(self, text: str) -> None:
        try:
            await self.client.post(f"https://api.telegram.org/bot{self.tg_token}/sendMessage",
                                   json={"chat_id": self.tg_chat, "text": "Kalshi signal: " + text}, timeout=5)
        except Exception as e:  # noqa: BLE001
            log.warning("telegram send failed: %s", e)
