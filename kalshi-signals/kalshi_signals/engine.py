"""Signal engine: compare model fair value with Kalshi quotes and flag edges after fees."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .kalshi import Market
from .model import PROB_CLAMP, prob_avg_at_least, taker_fee
from .spot import SpotBook


@dataclass
class EngineConfig:
    min_edge: float = 0.04          # required edge per contract, in dollars, after fees
    min_price: float = 0.05         # ignore asks below/above these (tails are where models break)
    max_price: float = 0.95
    min_secs_left: float = 15.0     # don't signal in the last N seconds
    max_secs_left: float = 900.0
    window: float = 60.0            # settlement averaging window (seconds)
    fee_rate: float = 0.07
    contracts: int = 1
    prob_clamp: float = PROB_CLAMP  # model fair is clamped to [1-c, c]
    cooldown_secs: float = 60.0     # per market+side
    max_entries_per_side: int = 2   # per market
    max_quote_age: float = 5.0
    require_basis: bool = True      # wait until the proxy-vs-BRTI gap has been measured once


@dataclass
class Evaluation:
    ticker: str
    asset: str
    now: float
    secs_left: float
    spot: float | None = None
    strike: float | None = None
    sigma: float | None = None
    fair_yes: float | None = None
    yes_bid: float | None = None
    yes_ask: float | None = None
    edge_yes: float | None = None
    edge_no: float | None = None
    skip_reason: str = ""


@dataclass
class Signal:
    ticker: str
    asset: str
    side: str           # "yes" or "no"
    price: float        # ask you'd pay for that side
    fair: float         # model probability that side wins
    edge: float         # fair - price - fee
    fee: float
    size_available: float | None
    secs_left: float
    spot: float
    strike: float
    ts: float = field(default_factory=time.time)


def clamp_prob(p: float, c: float) -> float:
    return min(max(p, 1 - c), c)


def side_edges(fair_yes: float, yes_bid: float | None, yes_ask: float | None, cfg: EngineConfig,
               slippage: float = 0.0) -> list[tuple[str, float, float, float, float]]:
    """(side, price, side_fair, edge, fee) for YES and NO, with price = ask + slippage."""
    out = []
    if yes_ask is not None:
        price = min(yes_ask + slippage, 1.0)
        fee = taker_fee(price, cfg.contracts, cfg.fee_rate)
        out.append(("yes", price, fair_yes, fair_yes - price - fee, fee))
    if yes_bid is not None:
        price = min(round(1.0 - yes_bid, 4) + slippage, 1.0)
        fee = taker_fee(price, cfg.contracts, cfg.fee_rate)
        out.append(("no", price, 1 - fair_yes, (1 - fair_yes) - price - fee, fee))
    return out


def passes(price: float, edge: float, cfg: EngineConfig) -> bool:
    return edge >= cfg.min_edge and cfg.min_price <= price <= cfg.max_price


class Engine:
    def __init__(self, cfg: EngineConfig, spot: SpotBook):
        self.cfg = cfg
        self.spot = spot
        self._last_signal: dict[tuple[str, str], float] = {}
        self._entries: dict[tuple[str, str], int] = {}

    def fair_yes(self, m: Market, now: float) -> tuple[float | None, Evaluation]:
        ev = Evaluation(m.ticker, m.asset, now, m.secs_to_close(now), strike=m.strike,
                        yes_bid=m.yes_bid, yes_ask=m.yes_ask)
        s = self.spot.adjusted_price(m.asset, now)
        sigma = self.spot.sigma(m.asset)
        ev.spot, ev.sigma = s, sigma
        if m.strike is None:
            ev.skip_reason = "no strike yet"
        elif s is None:
            ev.skip_reason = "no spot"
        elif sigma is None:
            ev.skip_reason = "vol warming up"
        elif ev.secs_left <= 0:
            ev.skip_reason = "closed"
        elif self.cfg.require_basis and self.spot.basis_obs[m.asset] == 0:
            ev.skip_reason = "calibrating BRTI basis"
        if ev.skip_reason:
            return None, ev

        known = None
        if ev.secs_left < self.cfg.window:
            raw = self.spot.avg_between(m.asset, m.close_time - self.cfg.window, now)
            known = None if raw is None else raw + self.spot.basis[m.asset]
        p_above = prob_avg_at_least(m.strike, s, ev.secs_left, sigma, self.cfg.window, known)
        p_yes = p_above if m.strike_type in ("greater", "greater_or_equal") else 1.0 - p_above
        p_yes = clamp_prob(p_yes, self.cfg.prob_clamp)
        ev.fair_yes = p_yes
        return p_yes, ev

    def evaluate(self, m: Market, now: float | None = None) -> tuple[Evaluation, list[Signal]]:
        now = now or time.time()
        fair, ev = self.fair_yes(m, now)
        if fair is None:
            return ev, []
        cfg = self.cfg
        signals: list[Signal] = []
        sizes = {"yes": m.yes_ask_size, "no": m.yes_bid_size}
        candidates = side_edges(fair, m.yes_bid, m.yes_ask, cfg)
        for side, _, _, edge, _ in candidates:
            setattr(ev, f"edge_{side}", edge)

        if not (cfg.min_secs_left <= ev.secs_left <= cfg.max_secs_left):
            ev.skip_reason = "outside time window"
            return ev, []
        if now - m.quote_ts > cfg.max_quote_age:
            ev.skip_reason = "stale quote"
            return ev, []

        for side, price, side_fair, edge, fee in candidates:
            size = sizes[side]
            if not passes(price, edge, cfg):
                continue
            if size is not None and size <= 0:
                continue
            key = (m.ticker, side)
            if now - self._last_signal.get(key, 0.0) < cfg.cooldown_secs:
                continue
            if self._entries.get(key, 0) >= cfg.max_entries_per_side:
                continue
            self._last_signal[key] = now
            self._entries[key] = self._entries.get(key, 0) + 1
            signals.append(Signal(m.ticker, m.asset, side, price, side_fair, edge, fee, size,
                                  ev.secs_left, ev.spot, m.strike, now))
        return ev, signals
