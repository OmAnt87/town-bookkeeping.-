import math

from kalshi_signals.backtest import Trade, simulate, stats, vol_series
from kalshi_signals.engine import EngineConfig

T0 = 1_800_000_000 - (1_800_000_000 % 900)


def flat_spot(price=100.0, start=T0 - 7200, end=T0 + 3600, wiggle=0.0005):
    """1-minute candles alternating up/down so vol is non-zero but the level stays put."""
    out = {}
    for i, t in enumerate(range(start, end, 60)):
        c = price * (1 + (wiggle if i % 2 else -wiggle))
        out[t] = [c, c, c, c]
    return out


def market(result="yes", strike=100.0, bid=0.30, ask=0.32, open_ts=T0):
    quotes = [[open_ts + 60 * k, bid, ask] for k in range(1, 16)]
    return {"ticker": f"M{open_ts}", "open_ts": open_ts, "close_ts": open_ts + 900, "strike": strike,
            "strike_type": "greater_or_equal", "result": result, "exp_value": None, "quotes": quotes}


def test_vol_uses_only_past_returns():
    spot = flat_spot()
    sig = vol_series(spot)
    t = T0 + 600
    # mutate the future; vol available at t must not change
    future = dict(spot)
    for k in future:
        if k >= t:
            future[k] = [500.0] * 4
    assert vol_series(future)[t] == sig[t]


def test_cheap_yes_is_bought_once_per_side_and_scored():
    spot = flat_spot(price=100.0)
    # spot slightly above strike, fair > .5, yes ask .32 -> big edge; market resolves YES
    trades, decisions = simulate("SOL", [market(strike=99.98)], spot, EngineConfig(min_edge=0.04), slippage=0.01)
    yes = [t for t in trades if t.side == "yes"]
    assert len(yes) == 1                       # one entry per side per market
    t = yes[0]
    assert t.won and math.isclose(t.fill, 0.33)
    assert math.isclose(t.pnl, 1 - 0.33 - t.fee)
    assert all(60 <= d.secs_left <= 840 for d in decisions)


def test_losing_trade_pnl_negative():
    spot = flat_spot(price=100.0)
    trades, _ = simulate("SOL", [market(result="no", strike=99.98)], spot, EngineConfig(min_edge=0.04), 0.0)
    assert trades and all(t.pnl < 0 for t in trades if t.side == "yes")


def test_basis_learned_from_strike_shifts_fair():
    spot = flat_spot(price=100.0, wiggle=0.0)
    spot[T0 - 60] = [100.0] * 4
    # strike 100.5 while proxy averages 100 -> basis +0.5, so adjusted spot == strike -> fair ~0.5 (clamped vol floor)
    _, dec = simulate("SOL", [market(strike=100.5, bid=0.49, ask=0.51)], spot, EngineConfig(), 0.0)
    assert dec and all(abs(d.fair_yes - 0.5) < 1e-9 for d in dec)


def test_stats_bootstrap_by_market():
    tr = [Trade("SOL", f"M{i % 10}", 0, 0, 300, "yes", 0.5, 0.02, 0.6, 0.08, i % 2 == 0,
                0.48 if i % 2 == 0 else -0.52) for i in range(40)]
    st = stats(tr)
    assert st.n == 40 and st.markets == 10
    assert st.lo <= st.mean <= st.hi
