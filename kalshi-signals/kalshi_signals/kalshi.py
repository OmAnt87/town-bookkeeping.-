"""Kalshi market data: public REST polling and authenticated WebSocket ticker stream."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx
import websockets

log = logging.getLogger(__name__)

REST_BASE = "https://api.elections.kalshi.com/trade-api/v2"
WS_URL = "wss://api.elections.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"
SERIES = {"BTC": "KXBTC15M", "ETH": "KXETH15M", "SOL": "KXSOL15M"}


def iso_to_epoch(s: str | None) -> float | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _num(x) -> float | None:
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def read_price(d: dict, key: str) -> float | None:
    """Kalshi prices come as `<key>_dollars` strings (newer) or integer cents `<key>` (older)."""
    v = _num(d.get(f"{key}_dollars"))
    if v is not None:
        return v
    c = _num(d.get(key))
    return None if c is None else c / 100.0


def read_size(d: dict, key: str) -> float | None:
    for k in (f"{key}_size_fp", f"{key}_size"):
        v = _num(d.get(k))
        if v is not None:
            return v
    return None


@dataclass
class Market:
    ticker: str
    asset: str
    open_time: float
    close_time: float
    strike: float | None
    strike_type: str
    status: str = ""
    yes_bid: float | None = None
    yes_ask: float | None = None
    yes_bid_size: float | None = None
    yes_ask_size: float | None = None
    quote_ts: float = 0.0
    result: str = ""
    expiration_value: float | None = None
    extra: dict = field(default_factory=dict)

    def secs_to_close(self, now: float | None = None) -> float:
        return self.close_time - (now or time.time())

    def apply_quote(self, d: dict, ts: float | None = None) -> None:
        for attr, key in (("yes_bid", "yes_bid"), ("yes_ask", "yes_ask")):
            v = read_price(d, key)
            if v is not None:
                setattr(self, attr, v)
        for attr, key in (("yes_bid_size", "yes_bid"), ("yes_ask_size", "yes_ask")):
            v = read_size(d, key)
            if v is not None:
                setattr(self, attr, v)
        self.quote_ts = ts or time.time()


def parse_market(d: dict, asset: str) -> Market:
    m = Market(
        ticker=d["ticker"],
        asset=asset,
        open_time=iso_to_epoch(d.get("open_time")) or 0.0,
        close_time=iso_to_epoch(d.get("close_time")) or 0.0,
        strike=_num(d.get("floor_strike")),
        strike_type=d.get("strike_type", "greater_or_equal"),
        status=d.get("status", ""),
        result=d.get("result", "") or "",
        expiration_value=_num(d.get("expiration_value")),
    )
    m.apply_quote(d)
    return m


class KalshiRest:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def open_markets(self, series: str) -> list[dict]:
        r = await self.client.get(f"{REST_BASE}/markets", params={"series_ticker": series, "status": "open", "limit": 20})
        r.raise_for_status()
        return r.json().get("markets", [])

    async def markets_by_tickers(self, tickers: list[str]) -> list[dict]:
        r = await self.client.get(f"{REST_BASE}/markets", params={"tickers": ",".join(tickers)})
        r.raise_for_status()
        return r.json().get("markets", [])

    async def market(self, ticker: str) -> dict:
        r = await self.client.get(f"{REST_BASE}/markets/{ticker}")
        r.raise_for_status()
        return r.json()["market"]


class Signer:
    """RSA-PSS request signer for Kalshi API keys (needed only for the WebSocket)."""

    def __init__(self, key_id: str, private_key_pem: bytes):
        from cryptography.hazmat.primitives import serialization

        self.key_id = key_id
        self.key = serialization.load_pem_private_key(private_key_pem, password=None)

    @classmethod
    def from_file(cls, key_id: str, path: str | Path) -> "Signer":
        return cls(key_id, Path(path).expanduser().read_bytes())

    def headers(self, method: str, path: str, ts_ms: int | None = None) -> dict[str, str]:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        ts = str(ts_ms if ts_ms is not None else int(time.time() * 1000))
        sig = self.key.sign(
            (ts + method + path).encode(),
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
            "KALSHI-ACCESS-TIMESTAMP": ts,
        }


class KalshiWs:
    """Streams `ticker` updates for the markets in `markets` (a shared dict ticker -> Market)."""

    def __init__(self, signer: Signer, markets: dict[str, Market], on_update):
        self.signer = signer
        self.markets = markets
        self.on_update = on_update
        self._ws = None
        self._subscribed: set[str] = set()
        self._msg_id = 0

    async def subscribe(self, tickers: list[str]) -> None:
        new = [t for t in tickers if t not in self._subscribed]
        if not new or self._ws is None:
            return
        self._msg_id += 1
        await self._ws.send(json.dumps({"id": self._msg_id, "cmd": "subscribe",
                                        "params": {"channels": ["ticker"], "market_tickers": new}}))
        self._subscribed.update(new)

    def handle(self, msg: dict) -> None:
        typ = msg.get("type")
        if typ == "ticker":
            body = msg.get("msg", {})
            m = self.markets.get(body.get("market_ticker"))
            if m:
                m.apply_quote(body)
                self.on_update()
        elif typ == "error":
            log.warning("kalshi ws error: %s", msg)

    async def run(self) -> None:
        backoff = 1.0
        while True:
            try:
                headers = self.signer.headers("GET", WS_PATH)
                async with websockets.connect(WS_URL, additional_headers=headers, ping_interval=15) as ws:
                    self._ws, self._subscribed = ws, set()
                    log.info("kalshi websocket connected")
                    backoff = 1.0
                    await self.subscribe(list(self.markets))
                    async for raw in ws:
                        self.handle(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("kalshi ws error: %s; reconnecting in %.0fs", e, backoff)
            self._ws = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)
