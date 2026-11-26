"""CSV logging for backtests plus a paper-trade ledger that scores signals at settlement."""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from pathlib import Path

from .engine import Evaluation, Signal

TICK_FIELDS = ["ts", "ticker", "asset", "secs_left", "spot", "strike", "sigma", "basis",
               "fair_yes", "yes_bid", "yes_ask", "edge_yes", "edge_no", "skip_reason"]
SIGNAL_FIELDS = ["ts", "ticker", "asset", "side", "price", "fair", "edge", "fee", "size_available",
                 "secs_left", "spot", "strike"]
RESULT_FIELDS = ["ticker", "asset", "close_time", "strike", "expiration_value", "result"]
TRADE_FIELDS = SIGNAL_FIELDS + ["result", "pnl"]


class _Csv:
    def __init__(self, path: Path, fields: list[str]):
        new = not path.exists() or path.stat().st_size == 0
        self.f = path.open("a", newline="")
        self.w = csv.DictWriter(self.f, fieldnames=fields, extrasaction="ignore")
        if new:
            self.w.writeheader()

    def write(self, row: dict) -> None:
        self.w.writerow(row)
        self.f.flush()


@dataclass
class Score:
    trades: int = 0
    wins: int = 0
    pnl: float = 0.0
    edge_sum: float = 0.0


class Ledger:
    def __init__(self, data_dir: str | Path):
        d = Path(data_dir)
        d.mkdir(parents=True, exist_ok=True)
        self.ticks = _Csv(d / "ticks.csv", TICK_FIELDS)
        self.signals = _Csv(d / "signals.csv", SIGNAL_FIELDS)
        self.results = _Csv(d / "results.csv", RESULT_FIELDS)
        self.trades = _Csv(d / "paper_trades.csv", TRADE_FIELDS)
        self.open: dict[str, list[Signal]] = {}
        self.score = Score()
        self._reload_open(d)

    def _reload_open(self, d: Path) -> None:
        """Restore signals that were logged but never settled (e.g. after a restart)."""
        sig_path, trade_path = d / "signals.csv", d / "paper_trades.csv"
        if not sig_path.exists():
            return
        key = lambda r: (r["ticker"], r["side"], str(round(float(r["ts"]), 3)))  # noqa: E731
        done = set()
        if trade_path.exists():
            with trade_path.open() as f:
                done = {key(r) for r in csv.DictReader(f)}
        with sig_path.open() as f:
            for r in csv.DictReader(f):
                if key(r) in done:
                    continue
                num = lambda k: float(r[k]) if r.get(k) not in (None, "") else None  # noqa: E731
                s = Signal(r["ticker"], r["asset"], r["side"], num("price"), num("fair"), num("edge"), num("fee"),
                           num("size_available"), num("secs_left"), num("spot"), num("strike"), num("ts"))
                self.open.setdefault(s.ticker, []).append(s)

    def log_tick(self, ev: Evaluation, basis: float) -> None:
        row = asdict(ev)
        row["ts"] = round(ev.now, 3)
        row["basis"] = round(basis, 4)
        self.ticks.write({k: (round(v, 6) if isinstance(v, float) else v) for k, v in row.items()})

    def record_signal(self, s: Signal) -> None:
        self.signals.write(asdict(s))
        self.open.setdefault(s.ticker, []).append(s)

    def settle(self, ticker: str, asset: str, close_time: float, strike, exp_value, result: str) -> list[dict]:
        self.results.write({"ticker": ticker, "asset": asset, "close_time": close_time, "strike": strike,
                            "expiration_value": exp_value, "result": result})
        done = []
        for s in self.open.pop(ticker, []):
            win = s.side == result
            pnl = (1.0 if win else 0.0) - s.price - s.fee
            row = asdict(s) | {"result": result, "pnl": round(pnl, 4)}
            self.trades.write(row)
            self.score.trades += 1
            self.score.wins += win
            self.score.pnl += pnl
            self.score.edge_sum += s.edge
            done.append(row)
        return done

    def summary(self) -> str:
        sc = self.score
        if not sc.trades:
            return "paper: no settled trades yet"
        return (f"paper: {sc.trades} trades | win {sc.wins / sc.trades:.0%} | "
                f"P&L ${sc.pnl:+.2f} (1 contract each) | avg predicted edge {sc.edge_sum / sc.trades * 100:+.1f}c "
                f"vs realized {sc.pnl / sc.trades * 100:+.1f}c")

