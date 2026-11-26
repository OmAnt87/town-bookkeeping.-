"""Entry point: python -m kalshi_signals.main --help"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import time

import httpx

from .alerts import Alerter
from .engine import Engine, EngineConfig, Evaluation
from .kalshi import SERIES, KalshiRest, KalshiWs, Market, Signer, parse_market
from .ledger import Ledger
from .model import PROB_CLAMP, VOL_FLOOR_ANNUAL, VOL_HALFLIFE_SECS, per_sec_to_annual
from .spot import SpotBook, coinbase_feed, kraken_feed, sampler

log = logging.getLogger("kalshi_signals")


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Signal-only scanner for Kalshi 15-min BTC/ETH/SOL up/down markets.")
    p.add_argument("--assets", nargs="+", default=["BTC", "ETH", "SOL"], choices=list(SERIES))
    p.add_argument("--min-edge", type=float, default=0.04, help="required edge after fees, dollars/contract")
    p.add_argument("--min-price", type=float, default=0.05)
    p.add_argument("--max-price", type=float, default=0.95)
    p.add_argument("--min-secs-left", type=float, default=15)
    p.add_argument("--max-secs-left", type=float, default=900)
    p.add_argument("--cooldown", type=float, default=60)
    p.add_argument("--max-entries", type=int, default=2, help="max signals per market per side")
    p.add_argument("--fee-rate", type=float, default=0.07)
    p.add_argument("--prob-clamp", type=float, default=PROB_CLAMP)
    p.add_argument("--vol-halflife", type=float, default=VOL_HALFLIFE_SECS, help="seconds")
    p.add_argument("--vol-floor", type=float, default=VOL_FLOOR_ANNUAL, help="annualized")
    p.add_argument("--poll", type=float, default=1.0, help="REST poll interval when no API key (seconds)")
    p.add_argument("--status-every", type=float, default=10, help="status print interval (seconds)")
    p.add_argument("--data-dir", default="data")
    p.add_argument("--no-bell", action="store_true")
    p.add_argument("--no-require-basis", action="store_true",
                   help="signal before the proxy-vs-BRTI gap is calibrated (not recommended)")
    p.add_argument("--run-for", type=float, default=0, help="exit after N seconds (0 = forever)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def make_signer() -> Signer | None:
    key_id = os.environ.get("KALSHI_API_KEY_ID")
    path = os.environ.get("KALSHI_PRIVATE_KEY_PATH")
    if key_id and path:
        return Signer.from_file(key_id, path)
    return None


def make_signer_configured() -> bool:
    return bool(os.environ.get("KALSHI_API_KEY_ID") and os.environ.get("KALSHI_PRIVATE_KEY_PATH"))


def status_line(ev: Evaluation, spot: SpotBook) -> str:
    mins, secs = divmod(max(int(ev.secs_left), 0), 60)
    sig = spot.sigma(ev.asset)
    vol = f"{per_sec_to_annual(sig):.0%}" if sig else "--"
    f = lambda x, n=3: "--" if x is None else f"{x:.{n}f}"  # noqa: E731
    e = lambda x: "--" if x is None else f"{x * 100:+.1f}c"  # noqa: E731
    spot_s = "--" if ev.spot is None else f"{ev.spot:,.2f}"
    strike_s = "--" if ev.strike is None else f"{ev.strike:,.2f}"
    tail = f" [{ev.skip_reason}]" if ev.skip_reason else ""
    return (f"{ev.asset} {mins:2d}:{secs:02d} | spot {spot_s} vs {strike_s} | vol {vol} basis {spot.basis[ev.asset]:+.2f} | "
            f"fair {f(ev.fair_yes)} bid {f(ev.yes_bid)} ask {f(ev.yes_ask)} | edge Y {e(ev.edge_yes)} N {e(ev.edge_no)}{tail}")


class App:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.client = httpx.AsyncClient(timeout=10, headers={"User-Agent": "kalshi-signals/0.1"})
        self.rest = KalshiRest(self.client)
        self.spot = SpotBook(args.assets, vol_halflife=args.vol_halflife, vol_floor_annual=args.vol_floor)
        self.engine = Engine(EngineConfig(
            min_edge=args.min_edge, min_price=args.min_price, max_price=args.max_price,
            min_secs_left=args.min_secs_left, max_secs_left=args.max_secs_left, fee_rate=args.fee_rate,
            prob_clamp=args.prob_clamp, cooldown_secs=args.cooldown, max_entries_per_side=args.max_entries,
            max_quote_age=30.0 if make_signer_configured() else max(5.0, args.poll * 3), require_basis=not args.no_require_basis), self.spot)
        self.ledger = Ledger(args.data_dir)
        self.alerter = Alerter(self.client, bell=not args.no_bell)
        self.markets: dict[str, Market] = {}
        self.pending: dict[str, Market] = {}
        self.signer = make_signer()
        self.ws = KalshiWs(self.signer, self.markets, self.spot.changed.set) if self.signer else None

    # ---- market discovery / polling -----------------------------------
    def _track(self, d: dict, asset: str, now: float, update_quote: bool) -> Market | None:
        fresh = parse_market(d, asset)
        m = self.markets.get(fresh.ticker)
        if m is None:
            if not (fresh.open_time <= now < fresh.close_time):
                return None
            self.markets[fresh.ticker] = m = fresh
            m.quote_ts = now
            log.info("tracking %s (strike %s, closes %s)", m.ticker, m.strike,
                     time.strftime("%H:%M:%S", time.localtime(m.close_time)))
            self._observe_strike(m)
            return m
        had_strike = m.strike is not None
        m.strike = fresh.strike if fresh.strike is not None else m.strike
        m.status = fresh.status
        if not had_strike and m.strike is not None:
            self._observe_strike(m)
        # WS ticker only fires on change, so refresh quiet markets from REST as a fallback
        if update_quote or (self.ws is not None and now - m.quote_ts > 10):
            m.apply_quote(d, now)
        return m

    def _observe_strike(self, m: Market) -> None:
        if m.strike:
            obs = self.spot.observe_brti_average(m.asset, m.strike, m.open_time - 60, m.open_time)
            if obs is not None:
                log.info("%s basis obs %+.2f -> using %+.2f", m.asset, obs, self.spot.basis[m.asset])

    def _retire_closed(self, now: float) -> None:
        for t, m in list(self.markets.items()):
            if m.close_time <= now:
                self.pending[t] = self.markets.pop(t)

    async def discover(self) -> None:
        now = time.time()
        for asset in self.args.assets:
            rows = await self.rest.open_markets(SERIES[asset])
            for d in rows:
                m = self._track(d, asset, now, update_quote=self.ws is None)
                if m and self.ws:
                    await self.ws.subscribe([m.ticker])
        self._last_discovery = time.time()

    async def poll_quotes(self) -> None:
        if not self.markets:
            return
        now = time.time()
        for d in await self.rest.markets_by_tickers(list(self.markets)):
            m = self.markets.get(d.get("ticker"))
            if m:
                self._track(d, m.asset, now, update_quote=True)
        self.spot.changed.set()

    def _need_discovery(self, now: float) -> bool:
        if now - self._last_discovery >= 15:
            return True
        tracked = {m.asset for m in self.markets.values()}
        # right after a rollover, look for the new window every couple of seconds
        return any(a not in tracked for a in self.args.assets) and now - self._last_discovery >= 2

    async def discovery_loop(self) -> None:
        self._last_discovery = 0.0
        interval = 2.0 if self.ws else self.args.poll
        backoff = 0.0
        while True:
            t0 = time.time()
            try:
                self._retire_closed(t0)
                if self._need_discovery(t0):
                    await self.discover()
                elif self.ws is None:
                    await self.poll_quotes()
                backoff = 0.0
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 429:
                    backoff = min(max(backoff * 2, 2.0), 15.0)
                    log.warning("Kalshi rate limit hit; backing off %.0fs (an API key + WebSocket avoids this)", backoff)
                else:
                    log.warning("Kalshi REST error: %s", e)
            except Exception as e:  # noqa: BLE001
                log.warning("Kalshi REST error: %s", e)
            await asyncio.sleep(max(0.05, interval - (time.time() - t0)) + backoff)

    # ---- settlement ----------------------------------------------------
    async def settlement_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            now = time.time()
            for t, m in list(self.pending.items()):
                if now < m.close_time + 5:
                    continue
                if now > m.close_time + 3600:
                    log.warning("gave up waiting for %s settlement", t)
                    self.pending.pop(t)
                    continue
                try:
                    d = await self.rest.market(t)
                except Exception as e:  # noqa: BLE001
                    log.debug("settle check %s failed: %s", t, e)
                    continue
                result = d.get("result") or ""
                if result not in ("yes", "no"):
                    continue
                exp = d.get("expiration_value")
                exp_f = float(exp) if exp not in (None, "") else None
                if exp_f:
                    self.spot.observe_brti_average(m.asset, exp_f, m.close_time - 60, m.close_time)
                for row in self.ledger.settle(t, m.asset, m.close_time, m.strike, exp_f, result):
                    print(f"settled {t}: {row['side'].upper()} @ {row['price']:.3f} -> {result.upper()} "
                          f"P&L {row['pnl']:+.3f}", flush=True)
                log.info("%s settled %s (exp %s vs strike %s). %s", t, result.upper(), exp, m.strike,
                         self.ledger.summary())
                self.pending.pop(t)

    # ---- evaluation ----------------------------------------------------
    async def engine_loop(self) -> None:
        last_tick_log: dict[str, int] = {}
        last_status = 0.0
        while True:
            try:
                await asyncio.wait_for(self.spot.changed.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            self.spot.changed.clear()
            now = time.time()
            evs = []
            for m in list(self.markets.values()):
                ev, signals = self.engine.evaluate(m, now)
                evs.append(ev)
                for s in signals:
                    self.ledger.record_signal(s)
                    self.alerter.send(s)
                if last_tick_log.get(m.ticker) != int(now):
                    last_tick_log[m.ticker] = int(now)
                    self.ledger.log_tick(ev, self.spot.basis[m.asset])
            if now - last_status >= self.args.status_every:
                last_status = now
                for ev in sorted(evs, key=lambda e: e.asset):
                    print(status_line(ev, self.spot), flush=True)
                if not evs:
                    print("no open markets tracked yet...", flush=True)
            await asyncio.sleep(0.05)  # cap evaluation rate at ~20/s

    async def run(self) -> None:
        mode = "WebSocket (authenticated)" if self.ws else f"REST polling every {self.args.poll}s (no API key set)"
        print(f"kalshi-signals | SIGNAL-ONLY, no orders are placed | Kalshi data: {mode}", flush=True)
        await self.spot.seed_vol_from_candles(self.client)
        for t, sigs in list(self.ledger.open.items()):  # resume settling signals from a previous run
            try:
                self.pending[t] = parse_market(await self.rest.market(t), sigs[0].asset)
                print(f"resuming {len(sigs)} unsettled paper signal(s) on {t}", flush=True)
            except Exception as e:  # noqa: BLE001
                log.warning("could not resume %s: %s", t, e)
        tasks = [coinbase_feed(self.spot), kraken_feed(self.spot), sampler(self.spot),
                 self.discovery_loop(), self.settlement_loop(), self.engine_loop()]
        if self.ws:
            tasks.append(self.ws.run())
        try:
            if self.args.run_for:
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=self.args.run_for)
            else:
                await asyncio.gather(*tasks)
        except asyncio.TimeoutError:
            pass
        finally:
            print(self.ledger.summary(), flush=True)
            await self.client.aclose()


def main(argv=None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(App(args).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
