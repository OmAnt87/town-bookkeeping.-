"""Spot price proxy for BRTI built from Coinbase + Kraken public WebSockets."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque

import httpx
import websockets

from .model import BASIS_ALPHA, VOL_FLOOR_ANNUAL, VOL_HALFLIFE_SECS, EwmaVol

log = logging.getLogger(__name__)

COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
COINBASE_REST = "https://api.exchange.coinbase.com"
KRAKEN_WS = "wss://ws.kraken.com/v2"
COINBASE_IDS = {"BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD"}
KRAKEN_IDS = {"BTC": "BTC/USD", "ETH": "ETH/USD", "SOL": "SOL/USD"}


class SpotBook:
    """Latest mid per venue, a 1 Hz price history, a vol estimate, and a BRTI basis per asset."""

    def __init__(
        self,
        assets: list[str],
        stale_secs: float = 5.0,
        vol_halflife: float = VOL_HALFLIFE_SECS,
        vol_floor_annual: float = VOL_FLOOR_ANNUAL,
        vol_sample_secs: int = 5,
        history_secs: int = 3600,
    ):
        self.assets = assets
        self.stale_secs = stale_secs
        self.vol_sample_secs = vol_sample_secs
        self.quotes: dict[str, dict[str, tuple[float, float]]] = {a: {} for a in assets}
        self.history: dict[str, deque[tuple[int, float]]] = {a: deque(maxlen=history_secs) for a in assets}
        self.vol = {a: EwmaVol(vol_halflife, vol_floor_annual) for a in assets}
        # basis = BRTI - proxy, learned from Kalshi's published 60s averages
        self.basis: dict[str, float] = {a: 0.0 for a in assets}
        self.basis_obs: dict[str, int] = {a: 0 for a in assets}
        self.changed = asyncio.Event()

    # ---- updates -------------------------------------------------------
    def update(self, asset: str, venue: str, mid: float, ts: float | None = None) -> None:
        if asset in self.quotes and mid > 0:
            self.quotes[asset][venue] = (mid, ts or time.time())
            self.changed.set()

    def price(self, asset: str, now: float | None = None) -> float | None:
        """Average of fresh venue mids (raw proxy, without basis)."""
        now = now or time.time()
        fresh = [p for p, ts in self.quotes[asset].values() if now - ts <= self.stale_secs]
        return sum(fresh) / len(fresh) if fresh else None

    def adjusted_price(self, asset: str, now: float | None = None) -> float | None:
        p = self.price(asset, now)
        return None if p is None else p + self.basis[asset]

    def sample(self, now: float | None = None) -> None:
        """Call once per second: append to history and update vol every vol_sample_secs."""
        now = now or time.time()
        sec = int(now)
        for a in self.assets:
            p = self.price(a, now)
            if p is None:
                continue
            h = self.history[a]
            if h and h[-1][0] == sec:
                h[-1] = (sec, p)
                continue
            h.append((sec, p))
            if sec % self.vol_sample_secs == 0:
                prev = self._price_at(a, sec - self.vol_sample_secs)
                if prev:
                    self.vol[a].update(math.log(p / prev), self.vol_sample_secs)

    def _price_at(self, asset: str, sec: int) -> float | None:
        for s, p in reversed(self.history[asset]):
            if s == sec:
                return p
            if s < sec:
                return None
        return None

    def avg_between(self, asset: str, t0: float, t1: float, min_coverage: float = 0.5) -> float | None:
        """Mean raw proxy price over [t0, t1) from the 1 Hz history, or None if too sparse."""
        pts = [p for s, p in self.history[asset] if t0 <= s < t1]
        if not pts or len(pts) < min_coverage * max(t1 - t0, 1):
            return None
        return sum(pts) / len(pts)

    def observe_brti_average(self, asset: str, brti_avg: float, t0: float, t1: float) -> float | None:
        """Learn basis from a published 60s BRTI average (a strike or expiration value)."""
        ours = self.avg_between(asset, t0, t1, min_coverage=0.8)
        if ours is None:
            return None
        obs = brti_avg - ours
        n = self.basis_obs[asset]
        self.basis[asset] = obs if n == 0 else (1 - BASIS_ALPHA) * self.basis[asset] + BASIS_ALPHA * obs
        self.basis_obs[asset] = n + 1
        return obs

    def sigma(self, asset: str) -> float | None:
        return self.vol[asset].sigma()

    # ---- seeding -------------------------------------------------------
    async def seed_vol_from_candles(self, client: httpx.AsyncClient) -> None:
        """Seed vol with the last ~2 hours of Coinbase 1-minute candles."""
        for a in self.assets:
            try:
                r = await client.get(f"{COINBASE_REST}/products/{COINBASE_IDS[a]}/candles", params={"granularity": 60})
                r.raise_for_status()
                closes = [c[4] for c in sorted(r.json(), key=lambda c: c[0])][-121:]
                rets = [math.log(b / a_) for a_, b in zip(closes, closes[1:]) if a_ > 0 and b > 0]
                if len(rets) >= 20:
                    var_per_sec = sum(x * x for x in rets) / len(rets) / 60.0
                    self.vol[a].seed(var_per_sec, len(rets))
                    log.info("seeded %s vol from %d candles", a, len(rets))
            except Exception as e:  # noqa: BLE001 - seeding is best-effort
                log.warning("vol seed failed for %s: %s", a, e)


# ---- feeds ------------------------------------------------------------
async def _run_forever(name: str, coro_fn) -> None:
    backoff = 1.0
    while True:
        try:
            await coro_fn()
            backoff = 1.0
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("%s feed error: %s; reconnecting in %.0fs", name, e, backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 30)


def parse_coinbase(msg: dict) -> tuple[str, float] | None:
    if msg.get("type") != "ticker":
        return None
    asset = {v: k for k, v in COINBASE_IDS.items()}.get(msg.get("product_id"))
    try:
        mid = (float(msg["best_bid"]) + float(msg["best_ask"])) / 2
    except (KeyError, TypeError, ValueError):
        return None
    return (asset, mid) if asset else None


def parse_kraken(msg: dict) -> list[tuple[str, float]]:
    if msg.get("channel") != "ticker":
        return []
    rev = {v: k for k, v in KRAKEN_IDS.items()}
    out = []
    for d in msg.get("data", []):
        asset = rev.get(d.get("symbol"))
        try:
            mid = (float(d["bid"]) + float(d["ask"])) / 2
        except (KeyError, TypeError, ValueError):
            continue
        if asset:
            out.append((asset, mid))
    return out


async def coinbase_feed(book: SpotBook) -> None:
    async def run():
        async with websockets.connect(COINBASE_WS, ping_interval=20) as ws:
            ids = [COINBASE_IDS[a] for a in book.assets]
            await ws.send(json.dumps({"type": "subscribe", "product_ids": ids, "channels": ["ticker"]}))
            async for raw in ws:
                r = parse_coinbase(json.loads(raw))
                if r:
                    book.update(r[0], "coinbase", r[1])

    await _run_forever("coinbase", run)


async def kraken_feed(book: SpotBook) -> None:
    async def run():
        async with websockets.connect(KRAKEN_WS, ping_interval=20) as ws:
            syms = [KRAKEN_IDS[a] for a in book.assets]
            await ws.send(json.dumps({"method": "subscribe",
                                      "params": {"channel": "ticker", "symbol": syms, "event_trigger": "bbo"}}))
            async for raw in ws:
                for asset, mid in parse_kraken(json.loads(raw)):
                    book.update(asset, "kraken", mid)

    await _run_forever("kraken", run)


async def sampler(book: SpotBook) -> None:
    while True:
        book.sample()
        await asyncio.sleep(1.0 - (time.time() % 1.0) + 0.001)
