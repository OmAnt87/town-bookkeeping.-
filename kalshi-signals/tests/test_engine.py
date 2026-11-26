import time

from kalshi_signals.engine import Engine, EngineConfig
from kalshi_signals.kalshi import Market
from kalshi_signals.spot import SpotBook


def setup(spot_px=100.5, yes_bid=0.40, yes_ask=0.42, secs_left=300, **cfg):
    now = time.time()
    book = SpotBook(["BTC"], vol_floor_annual=0.0)
    book.update("BTC", "coinbase", spot_px, now)
    book.vol["BTC"].seed((0.40 / (365 * 24 * 3600) ** 0.5) ** 2, 100)
    book.basis_obs["BTC"] = 1
    m = Market("T", "BTC", now - 600, now + secs_left, 100.0, "greater_or_equal",
               yes_bid=yes_bid, yes_ask=yes_ask, yes_ask_size=10, yes_bid_size=10, quote_ts=now)
    return Engine(EngineConfig(**cfg), book), m, now


def test_cheap_yes_triggers_buy_yes():
    eng, m, now = setup()
    ev, sigs = eng.evaluate(m, now)
    assert ev.fair_yes > 0.6
    assert [s.side for s in sigs] == ["yes"]
    assert sigs[0].edge >= 0.04


def test_cheap_no_triggers_buy_no():
    eng, m, now = setup(spot_px=99.5, yes_bid=0.60, yes_ask=0.62)
    _, sigs = eng.evaluate(m, now)
    assert [s.side for s in sigs] == ["no"]
    assert sigs[0].price == 0.40


def test_fair_market_no_signal():
    eng, m, now = setup(spot_px=100.0, yes_bid=0.49, yes_ask=0.51)
    _, sigs = eng.evaluate(m, now)
    assert sigs == []


def test_cooldown_and_max_entries():
    eng, m, now = setup(cooldown_secs=10, max_entries_per_side=2)
    assert len(eng.evaluate(m, now)[1]) == 1
    assert eng.evaluate(m, now + 1)[1] == []       # cooldown
    for t in (now + 11, now + 30):                  # keep spot and quote fresh
        eng.spot.update("BTC", "coinbase", 100.5, t)
        m.quote_ts = t
        expected = 1 if t == now + 11 else 0       # allowed again, then max entries reached
        assert len(eng.evaluate(m, t)[1]) == expected


def test_skips_when_basis_uncalibrated_or_stale_or_late():
    eng, m, now = setup()
    eng.spot.basis_obs["BTC"] = 0
    ev, sigs = eng.evaluate(m, now)
    assert sigs == [] and "basis" in ev.skip_reason

    eng, m, now = setup()
    m.quote_ts = now - 60
    assert eng.evaluate(m, now)[1] == []

    eng, m, now = setup(secs_left=5)
    assert eng.evaluate(m, now)[1] == []


def test_less_strike_type_inverts():
    eng, m, now = setup(spot_px=100.5, yes_bid=0.40, yes_ask=0.42)
    m.strike_type = "less"
    _, sigs = eng.evaluate(m, now)
    assert [s.side for s in sigs] == ["no"]
