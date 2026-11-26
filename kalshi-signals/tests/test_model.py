import math

import pytest

from kalshi_signals.model import EwmaVol, annual_to_per_sec, prob_avg_at_least, taker_fee

SIG = annual_to_per_sec(0.40)


def test_at_the_money_is_half():
    assert prob_avg_at_least(100.0, 100.0, 600, SIG) == pytest.approx(0.5)


def test_monotonic_in_spot():
    lo = prob_avg_at_least(100.0, 99.9, 600, SIG)
    hi = prob_avg_at_least(100.0, 100.1, 600, SIG)
    assert lo < 0.5 < hi


def test_less_time_means_more_certain():
    far = prob_avg_at_least(100.0, 100.05, 800, SIG)
    near = prob_avg_at_least(100.0, 100.05, 90, SIG)
    assert near > far > 0.5


def test_before_window_matches_closed_form():
    t, w = 300.0, 60.0
    s, k = 101.0, 100.0
    var = SIG**2 * ((t - w) + w / 3)
    expected = 0.5 * (1 + math.erf(math.log(s / k) / math.sqrt(var) / math.sqrt(2)))
    assert prob_avg_at_least(k, s, t, SIG, w) == pytest.approx(expected)


def test_inside_window_known_average_dominates():
    # 50s of the 60s average already locked in well above strike; spot just dipped below.
    p = prob_avg_at_least(100.0, 99.95, 10, SIG, 60, known_avg=100.2)
    assert p > 0.99


def test_zero_time_is_deterministic():
    assert prob_avg_at_least(100.0, 101.0, 0, SIG, 60, known_avg=101.0) == 1.0
    assert prob_avg_at_least(100.0, 99.0, 0, SIG, 60, known_avg=99.0) == 0.0


def test_taker_fee_rounds_up_to_cent():
    assert taker_fee(0.50) == pytest.approx(0.02)   # 1.75c -> 2c
    assert taker_fee(0.90) == pytest.approx(0.01)   # 0.63c -> 1c
    assert taker_fee(0.50, contracts=100) == pytest.approx(0.0175)


def test_ewma_vol_converges_and_floors():
    v = EwmaVol(halflife_secs=60, floor_annual=0.0)
    for _ in range(500):
        v.update(0.001, 5)
        v.update(-0.001, 5)
    assert v.sigma() == pytest.approx(math.sqrt(0.001**2 / 5), rel=1e-6)
    floored = EwmaVol(floor_annual=0.5)
    floored.update(0.0, 5)
    assert floored.sigma() == pytest.approx(annual_to_per_sec(0.5))
