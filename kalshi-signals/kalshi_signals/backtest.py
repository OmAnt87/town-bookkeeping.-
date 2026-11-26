"""Walk-forward backtest on real Kalshi history.

    python -m kalshi_signals.backtest                      # SOL primary, BTC/ETH as extra out-of-sample checks
    python -m kalshi_signals.backtest --days-primary 60 --days-other 30

Data (cached under <data-dir>/cache, so reruns are fast):
  * Kalshi: every settled 15-min market (strike, result) and its 1-minute bid/ask candles.
  * Coinbase: 1-minute spot candles (proxy for the CF Benchmarks index).

Anti-overfitting protocol:
  1. The pricing model has NO parameters fitted to outcomes. Vol and the proxy-vs-index
     basis are estimated online from past prices only; half-life, clamp and basis
     smoothing are fixed constants in model.py, shared with the live scanner.
  2. Exactly one knob, --min-edge, is chosen from a small pre-declared grid, using ONLY
     the first --train-frac of the primary asset's history (chronological, no shuffling).
  3. That choice is frozen and evaluated once on the untouched later period, and on the
     other assets, which played no part in the choice.
  4. Uncertainty is reported with a bootstrap over markets (trades in the same market are
     correlated), and the model's forecasts are compared with the market's own mid-price.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .engine import EngineConfig, clamp_prob, passes, side_edges
from .kalshi import REST_BASE, SERIES, iso_to_epoch
from .model import BASIS_ALPHA, VOL_FLOOR_ANNUAL, VOL_HALFLIFE_SECS, EwmaVol, prob_avg_at_least, taker_fee
from .spot import COINBASE_IDS, COINBASE_REST

BLOCK = 6 * 3600          # Kalshi batch candle requests are capped at 10k candles
DAY = 86400
WINDOW = 60.0


# ---------------------------------------------------------------- data ----
class Fetcher:
    def __init__(self, cache_dir: Path, verbose: bool = True):
        self.cache = cache_dir
        self.client = httpx.Client(timeout=30, headers={"User-Agent": "kalshi-signals-backtest/0.1"})
        self.verbose = verbose

    def _get(self, url: str, params: dict) -> dict:
        delay = 1.0
        for _ in range(12):
            try:
                r = self.client.get(url, params=params)
            except httpx.TransportError:
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"giving up on {url}")

    def _cached(self, path: Path, final: bool, fetch):
        if path.exists():
            return json.loads(path.read_text())
        data = fetch()
        if final:  # only cache periods that can no longer change
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data))
        return data

    def kalshi_block(self, series: str, start: int) -> list[dict]:
        end = start + BLOCK
        final = end < time.time() - 3600

        def fetch():
            markets, cursor = [], None
            while True:
                params = {"series_ticker": series, "status": "settled", "min_close_ts": start + 1,
                          "max_close_ts": end, "limit": 200}
                if cursor:
                    params["cursor"] = cursor
                j = self._get(f"{REST_BASE}/markets", params)
                markets += j.get("markets", [])
                cursor = j.get("cursor")
                if not cursor:
                    break
            out = {}
            for m in markets:
                out[m["ticker"]] = {
                    "ticker": m["ticker"],
                    "open_ts": iso_to_epoch(m.get("open_time")),
                    "close_ts": iso_to_epoch(m.get("close_time")),
                    "strike": m.get("floor_strike"),
                    "strike_type": m.get("strike_type", "greater_or_equal"),
                    "result": m.get("result", ""),
                    "exp_value": m.get("expiration_value"),
                    "quotes": [],
                }
            tickers = list(out)
            for i in range(0, len(tickers), 25):
                chunk = tickers[i:i + 25]
                j = self._get(f"{REST_BASE}/markets/candlesticks", {
                    "market_tickers": ",".join(chunk), "start_ts": start - 900, "end_ts": end, "period_interval": 1})
                for mk in j.get("markets", []):
                    rec = out.get(mk.get("market_ticker"))
                    if rec is None:
                        continue
                    for c in mk.get("candlesticks", []):
                        rec["quotes"].append([c["end_period_ts"],
                                              _f(c.get("yes_bid", {}).get("close_dollars")),
                                              _f(c.get("yes_ask", {}).get("close_dollars"))])
            return list(out.values())

        return self._cached(self.cache / "kalshi" / series / f"{start}.json", final, fetch)

    def coinbase_day(self, product: str, day: int) -> dict[str, list[float]]:
        final = day + DAY < time.time() - 600

        def fetch():
            out = {}
            now = int(time.time()) - 120
            for s in range(day, day + DAY, 300 * 60):
                if s >= now:
                    break
                e = min(s + 299 * 60, day + DAY - 60, now)
                rows = self._get(f"{COINBASE_REST}/products/{product}/candles", {
                    "granularity": 60, "start": _iso(s), "end": _iso(e)})
                for t, lo, hi, op, cl, _v in rows:
                    out[str(int(t))] = [op, hi, lo, cl]
                time.sleep(0.15)
            return out

        return self._cached(self.cache / "coinbase" / product / f"{day}.json", final, fetch)

    def load(self, asset: str, start: int, end: int) -> tuple[list[dict], dict[int, list[float]]]:
        series = SERIES[asset]
        markets = []
        blocks = range(start - start % BLOCK, end, BLOCK)
        for i, b in enumerate(blocks):
            if self.verbose:
                print(f"\r  {asset}: Kalshi block {i + 1}/{len(blocks)}", end="", flush=True)
            markets += self.kalshi_block(series, b)
        spot: dict[int, list[float]] = {}
        days = range(start - start % DAY - DAY, end + DAY, DAY)
        for i, d in enumerate(days):
            if self.verbose:
                print(f"\r  {asset}: Coinbase day {i + 1}/{len(days)}      ", end="", flush=True)
            spot.update({int(k): v for k, v in self.coinbase_day(COINBASE_IDS[asset], d).items()})
        if self.verbose:
            print(f"\r  {asset}: {len(markets)} markets, {len(spot)} spot minutes          ")
        markets = [m for m in markets if m["open_ts"] and start <= m["open_ts"] < end]
        markets.sort(key=lambda m: m["open_ts"])
        return markets, spot


def _f(x) -> float | None:
    try:
        return None if x in (None, "") else float(x)
    except (TypeError, ValueError):
        return None


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------- simulation ----
@dataclass
class Trade:
    asset: str
    ticker: str
    open_ts: float
    ts: float
    secs_left: float
    side: str
    fill: float          # ask + slippage
    fee: float
    fair: float          # model prob that side wins
    pred_edge: float     # edge at decision time, on the quoted ask
    won: bool
    pnl: float


@dataclass
class Decision:
    asset: str
    ticker: str
    open_ts: float
    secs_left: float
    fair_yes: float
    mid: float | None
    outcome: float


def vol_series(spot: dict[int, list[float]]) -> dict[int, float]:
    """sigma per second available at time T (= candle start + 60), using returns up to T only."""
    vol = EwmaVol(VOL_HALFLIFE_SECS, VOL_FLOOR_ANNUAL)
    out: dict[int, float] = {}
    prev_t, prev_c = None, None
    for t in sorted(spot):
        c = spot[t][3]
        if prev_t is not None and c > 0 and prev_c > 0 and t - prev_t <= 600:
            vol.update(math.log(c / prev_c), t - prev_t)
        prev_t, prev_c = t, c
        if vol.samples >= 30:
            out[t + 60] = vol.sigma()
    return out


def simulate(asset: str, markets: list[dict], spot: dict[int, list[float]], cfg: EngineConfig,
             slippage: float, sigmas: dict[int, float] | None = None
             ) -> tuple[list[Trade], list[Decision]]:
    sigmas = sigmas if sigmas is not None else vol_series(spot)
    basis, basis_n = 0.0, 0
    trades: list[Trade] = []
    decisions: list[Decision] = []
    for m in markets:
        k, op, cl = m["strike"], m["open_ts"], m["close_ts"]
        if not k:
            continue
        pre = spot.get(int(op - 60))  # minute candle covering the strike's averaging window
        if pre:
            obs = k - sum(pre) / 4.0
            basis = obs if basis_n == 0 else (1 - BASIS_ALPHA) * basis + BASIS_ALPHA * obs
            basis_n += 1
        if basis_n == 0 or m["result"] not in ("yes", "no"):
            continue  # live scanner also waits for one basis observation
        y = 1.0 if m["result"] == "yes" else 0.0
        taken: set[str] = set()
        for ts, bid, ask in sorted(m["quotes"]):
            secs_left = cl - ts
            if not (max(cfg.min_secs_left, WINDOW) <= secs_left <= min(cfg.max_secs_left, cl - op - 60)):
                continue
            candle = spot.get(int(ts - 60))
            sigma = sigmas.get(int(ts))
            if not candle or not sigma:
                continue
            s = candle[3] + basis
            p_above = prob_avg_at_least(k, s, secs_left, sigma, WINDOW)
            fair = p_above if m["strike_type"] in ("greater", "greater_or_equal") else 1 - p_above
            fair = clamp_prob(fair, cfg.prob_clamp)
            bid = bid if bid is not None and 0.0 < bid < 1.0 else None
            ask = ask if ask is not None and 0.0 < ask < 1.0 else None
            mid = (bid + ask) / 2 if bid is not None and ask is not None else None
            decisions.append(Decision(asset, m["ticker"], op, secs_left, fair, mid, y))
            for side, price, side_fair, edge, _fee in side_edges(fair, bid, ask, cfg):
                if side in taken or not passes(price, edge, cfg):
                    continue
                taken.add(side)
                fill = min(price + slippage, 0.999)
                fee = taker_fee(fill, cfg.contracts, cfg.fee_rate)
                won = (side == "yes") == (y == 1.0)
                trades.append(Trade(asset, m["ticker"], op, ts, secs_left, side, fill, fee, side_fair, edge,
                                    won, (1.0 if won else 0.0) - fill - fee))
    return trades, decisions


# ------------------------------------------------------------- metrics ----
@dataclass
class Stats:
    n: int
    markets: int
    win_rate: float
    pnl: float
    mean: float
    lo: float
    hi: float
    pred_edge: float


def stats(trades: list[Trade], boot: int = 2000, seed: int = 7) -> Stats:
    if not trades:
        return Stats(0, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    by_mkt: dict[str, list[float]] = defaultdict(list)
    for t in trades:
        by_mkt[t.ticker].append(t.pnl)
    groups = list(by_mkt.values())
    rng = random.Random(seed)
    means = []
    for _ in range(boot):
        sample = [rng.choice(groups) for _ in groups]
        n = sum(len(g) for g in sample)
        means.append(sum(sum(g) for g in sample) / n)
    means.sort()
    pnl = sum(t.pnl for t in trades)
    return Stats(len(trades), len(groups), sum(t.won for t in trades) / len(trades), pnl, pnl / len(trades),
                 means[int(0.025 * boot)], means[int(0.975 * boot)],
                 sum(t.pred_edge for t in trades) / len(trades))


def fmt_stats(label: str, s: Stats) -> str:
    if s.n == 0:
        return f"  {label:<26} no trades"
    return (f"  {label:<26} {s.n:5d} trades / {s.markets:4d} mkts | win {s.win_rate:5.1%} | "
            f"P&L ${s.pnl:+8.2f} | per trade {s.mean * 100:+5.2f}c "
            f"[95% CI {s.lo * 100:+5.2f}, {s.hi * 100:+5.2f}] | predicted {s.pred_edge * 100:+5.2f}c")


BUCKETS = [(600, 901), (300, 600), (120, 300), (60, 120)]


def brier_table(decisions: list[Decision]) -> list[str]:
    rows = []
    for lo, hi in BUCKETS + [(0, 10_000)]:
        ds = [d for d in decisions if lo <= d.secs_left < hi and d.mid is not None]
        if not ds:
            continue
        bm = sum((d.fair_yes - d.outcome) ** 2 for d in ds) / len(ds)
        bk = sum((d.mid - d.outcome) ** 2 for d in ds) / len(ds)
        label = "all" if hi == 10_000 else f"{lo // 60}-{math.ceil(hi / 60)}m left"
        rows.append(f"    {label:<12} n={len(ds):6d}  model {bm:.4f}  market {bk:.4f}  "
                    f"{'MODEL better' if bm < bk else 'market better'} ({(bk - bm) / bk:+.1%} skill)")
    return rows


def calibration_table(decisions: list[Decision], bins: int = 10) -> list[str]:
    acc = defaultdict(lambda: [0, 0.0, 0.0])
    for d in decisions:
        b = min(int(d.fair_yes * bins), bins - 1)
        acc[b][0] += 1
        acc[b][1] += d.fair_yes
        acc[b][2] += d.outcome
    out = []
    for b in sorted(acc):
        n, f, y = acc[b]
        out.append(f"    fair {b / bins:.1f}-{(b + 1) / bins:.1f}: n={n:6d}  predicted {f / n:.3f}  actual {y / n:.3f}")
    return out


def write_csv(path: Path, rows: list) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(asdict(rows[0])))
        w.writeheader()
        for r in rows:
            w.writerow(asdict(r))


# ---------------------------------------------------------------- main ----
def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--primary", default="SOL", choices=list(SERIES))
    p.add_argument("--others", nargs="*", default=["BTC", "ETH"], choices=list(SERIES))
    p.add_argument("--days-primary", type=int, default=45)
    p.add_argument("--days-other", type=int, default=21)
    p.add_argument("--train-frac", type=float, default=0.6)
    p.add_argument("--grid", nargs="+", type=float, default=[0.02, 0.04, 0.06, 0.08],
                   help="min-edge candidates (keep this small)")
    p.add_argument("--min-train-trades", type=int, default=30)
    p.add_argument("--slippage", type=float, default=0.01, help="added to every fill price")
    p.add_argument("--min-price", type=float, default=0.05)
    p.add_argument("--max-price", type=float, default=0.95)
    p.add_argument("--data-dir", default="data")
    return p.parse_args(argv)


def main(argv=None) -> None:
    a = parse_args(argv)
    end = int(time.time()) - 3600
    end -= end % BLOCK
    fetcher = Fetcher(Path(a.data_dir) / "cache")
    out_dir = Path(a.data_dir) / "backtest"
    base = dict(min_price=a.min_price, max_price=a.max_price)

    print("Loading data (cached after first run)...")
    data = {a.primary: fetcher.load(a.primary, end - a.days_primary * DAY, end)}
    for o in a.others:
        if o != a.primary:
            data[o] = fetcher.load(o, end - a.days_other * DAY, end)
    sig = {k: vol_series(v[1]) for k, v in data.items()}

    # ---- 1. choose min_edge on the primary asset's TRAIN period only
    markets, spot = data[a.primary]
    split_ts = markets[int(len(markets) * a.train_frac)]["open_ts"]
    print(f"\n=== {a.primary}: choose min-edge on TRAIN ({_iso(int(markets[0]['open_ts']))[:10]} .. "
          f"{_iso(int(split_ts))[:10]}), slippage {a.slippage * 100:.0f}c + fees ===")
    best, best_pnl = None, -math.inf
    for e in a.grid:
        tr, _ = simulate(a.primary, markets, spot, EngineConfig(min_edge=e, **base), a.slippage, sig[a.primary])
        st = stats([t for t in tr if t.open_ts < split_ts])
        print(fmt_stats(f"min_edge {e:.2f}", st))
        if st.n >= a.min_train_trades and st.pnl > best_pnl:
            best, best_pnl = e, st.pnl
    if best is None:
        best = max(a.grid)
        print(f"  (no setting reached {a.min_train_trades} trades; defaulting to the strictest, {best:.2f})")
    print(f"  -> frozen: min_edge = {best:.2f}" + ("" if best_pnl > 0 else "  (note: nothing was profitable in TRAIN)"))
    cfg = EngineConfig(min_edge=best, **base)

    # ---- 2. evaluate frozen setting out of sample
    print(f"\n=== OUT-OF-SAMPLE with frozen min_edge {best:.2f} ===")
    all_trades, verdict = [], []
    for asset, (mk, sp) in data.items():
        tr, dec = simulate(asset, mk, sp, cfg, a.slippage, sig[asset])
        if asset == a.primary:
            tr = [t for t in tr if t.open_ts >= split_ts]
            dec = [d for d in dec if d.open_ts >= split_ts]
            label = f"{asset} TEST (last {1 - a.train_frac:.0%})"
        else:
            label = f"{asset} (never used to tune)"
        st = stats(tr)
        all_trades += tr
        print(fmt_stats(label, st))
        verdict.append((asset, st))
        print("   forecast accuracy (Brier, lower = better):")
        print("\n".join(brier_table(dec)))
        if asset == a.primary:
            print("   calibration of model fair value (test period):")
            print("\n".join(calibration_table(dec)))
        write_csv(out_dir / f"trades_{asset}.csv", tr)

    # ---- 3. plain-English verdict
    print("\n=== VERDICT ===")
    for asset, st in verdict:
        if st.n < 30:
            msg = "too few trades to judge"
        elif st.lo > 0:
            msg = "positive and the 95% CI excludes zero: evidence of edge (still paper-trade it live)"
        elif st.hi < 0:
            msg = "reliably NEGATIVE: do not trade this"
        else:
            msg = "CI includes zero: no reliable edge demonstrated"
        gap = "" if st.n == 0 else f"; realized {st.mean * 100:+.2f}c vs predicted {st.pred_edge * 100:+.2f}c per trade"
        print(f"  {asset}: {msg}{gap}")
    print(f"\nTrade-level CSVs: {out_dir}/trades_<ASSET>.csv")


if __name__ == "__main__":
    main()
