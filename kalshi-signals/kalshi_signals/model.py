"""Pricing math: fair probability, volatility estimate, fees. Pure functions, no I/O."""
from __future__ import annotations

import math

SECONDS_PER_YEAR = 365.0 * 24 * 3600

# Fixed a priori and shared by live and backtest. Deliberately NOT tuned on results.
VOL_HALFLIFE_SECS = 1800.0   # EWMA half-life for realized volatility
VOL_FLOOR_ANNUAL = 0.15
BASIS_ALPHA = 0.3            # weight on each new proxy-vs-index basis observation
PROB_CLAMP = 0.97
_SQRT2 = math.sqrt(2.0)


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def prob_avg_at_least(
    strike: float,
    spot: float,
    secs_to_close: float,
    sigma_per_sec: float,
    window: float = 60.0,
    known_avg: float | None = None,
) -> float:
    """P(simple average of price over the final `window` seconds >= strike).

    Kalshi's 15-min crypto markets settle on the 60-second average of CF Benchmarks'
    BRTI. Price is modeled as driftless Brownian motion in log space.

    * Before the averaging window starts (t >= window), the average is
      N(ln S, sigma^2 * ((t - window) + window/3)).
    * Inside the window (t < window), part of the average is already fixed
      (`known_avg`, over the elapsed `window - t` seconds); only the remaining
      t seconds are uncertain: variance = sigma^2 * t^3 / (3 * window^2).
    """
    if strike <= 0 or spot <= 0:
        raise ValueError("strike and spot must be positive")
    t = max(secs_to_close, 0.0)
    ln_k = math.log(strike)
    ln_s = math.log(spot)

    if t >= window:
        mean = ln_s
        var = sigma_per_sec**2 * ((t - window) + window / 3.0)
    else:
        elapsed = window - t
        ln_known = math.log(known_avg) if known_avg and known_avg > 0 else ln_s
        mean = (elapsed * ln_known + t * ln_s) / window
        var = sigma_per_sec**2 * t**3 / (3.0 * window**2)

    if var <= 1e-18:
        return 1.0 if mean >= ln_k else 0.0
    return norm_cdf((mean - ln_k) / math.sqrt(var))


def annual_to_per_sec(sigma_annual: float) -> float:
    return sigma_annual / math.sqrt(SECONDS_PER_YEAR)


def per_sec_to_annual(sigma_per_sec: float) -> float:
    return sigma_per_sec * math.sqrt(SECONDS_PER_YEAR)


class EwmaVol:
    """Exponentially weighted realized volatility from log returns of any spacing."""

    def __init__(self, halflife_secs: float = VOL_HALFLIFE_SECS, floor_annual: float = VOL_FLOOR_ANNUAL):
        self.halflife = halflife_secs
        self.floor = annual_to_per_sec(floor_annual)
        self.var_per_sec: float | None = None
        self.samples = 0

    def seed(self, var_per_sec: float, samples: int) -> None:
        self.var_per_sec = var_per_sec
        self.samples = samples

    def update(self, log_ret: float, dt_secs: float) -> None:
        if dt_secs <= 0:
            return
        x = log_ret * log_ret / dt_secs
        alpha = 1.0 - 0.5 ** (dt_secs / self.halflife)
        self.var_per_sec = x if self.var_per_sec is None else (1 - alpha) * self.var_per_sec + alpha * x
        self.samples += 1

    def sigma(self) -> float | None:
        if self.var_per_sec is None:
            return None
        return max(math.sqrt(self.var_per_sec), self.floor)


def taker_fee(price: float, contracts: int = 1, rate: float = 0.07) -> float:
    """Per-contract Kalshi taker fee: ceil_to_cent(rate * C * P * (1-P)) / C.

    Check Kalshi's current fee schedule; pass a different `rate` if it changes.
    """
    raw_cents = rate * contracts * price * (1 - price) * 100
    total_cents = math.ceil(round(raw_cents, 9))
    return total_cents / 100.0 / contracts
