"""Score the model against the market using logged data.

    python analyze.py [data_dir]

For every logged second of every settled market, compares the model's fair value
and the market mid-price against the actual outcome (Brier score, lower is better).
If the model doesn't beat the market mid, the signals are noise.
"""
from __future__ import annotations

import csv
import sys
from collections import defaultdict
from pathlib import Path

BUCKETS = [(600, 900), (300, 600), (120, 300), (60, 120), (0, 60)]


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open() as f:
        return list(csv.DictReader(f))


def main(data_dir: str = "data") -> None:
    d = Path(data_dir)
    results = {r["ticker"]: r["result"] for r in load(d / "results.csv") if r["result"] in ("yes", "no")}
    stats = defaultdict(lambda: [0, 0.0, 0.0])  # n, model brier, market brier
    for r in load(d / "ticks.csv"):
        res = results.get(r["ticker"])
        if res is None or not r["fair_yes"] or not r["yes_bid"] or not r["yes_ask"]:
            continue
        y = 1.0 if res == "yes" else 0.0
        fair, mid, secs = float(r["fair_yes"]), (float(r["yes_bid"]) + float(r["yes_ask"])) / 2, float(r["secs_left"])
        for lo, hi in BUCKETS:
            if lo <= secs < hi:
                for key in ((r["asset"], f"{lo}-{hi}s"), (r["asset"], "all")):
                    st = stats[key]
                    st[0] += 1
                    st[1] += (fair - y) ** 2
                    st[2] += (mid - y) ** 2
    print(f"settled markets with data: {len(results)}")
    print(f"{'asset':5} {'time left':>10} {'samples':>8} {'model':>8} {'market':>8}  verdict")
    for (asset, bucket), (n, mb, kb) in sorted(stats.items()):
        verdict = "model better" if mb / n < kb / n else "market better"
        print(f"{asset:5} {bucket:>10} {n:8d} {mb / n:8.4f} {kb / n:8.4f}  {verdict}")

    trades = load(d / "paper_trades.csv")
    if trades:
        pnl = sum(float(t["pnl"]) for t in trades)
        wins = sum(t["side"] == t["result"] for t in trades)
        pred = sum(float(t["edge"]) for t in trades)
        print(f"\npaper trades: {len(trades)} | wins {wins} ({wins / len(trades):.0%}) | "
              f"P&L ${pnl:+.2f} | predicted edge ${pred:+.2f}")
        print("Rule of thumb: you want a few hundred trades with realized P&L near predicted edge before risking money.")


if __name__ == "__main__":
    main(*sys.argv[1:])
