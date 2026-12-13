"""Hyperliquid backtest: next-bar fills, fees, funding direction, slippage, liquidation and funding alignment."""
import pytest

from trader import hl_backtest as bt


def series(closes, funding=None, opens=None):
    n = len(closes)
    return {"t": [i * 3_600_000 for i in range(n)], "o": opens or list(closes), "h": list(closes), "l": list(closes),
            "c": list(closes), "funding": funding or [0.0] * n}


def test_decision_at_close_fills_at_next_open():
    s = series([100, 100, 110, 121], opens=[100, 100, 110, 121])
    r = bt.simulate(s, [1, 1, 1, 1], fee=0)
    assert r["curve"] == pytest.approx([1.0, 1.0, 1.1, 1.21])        # bar 0 is flat; long from bar 1's open
    late = bt.simulate(s, [0, 0, 1, 1], fee=0)
    assert late["curve"][-1] == pytest.approx(1.0)                   # decided at close 2, in at 121: no gain


def test_round_trip_pays_fees_and_slippage_both_sides():
    s = series([100] * 4)
    r = bt.simulate(s, [1, 1, 0, 0], fee=0.001, slip=0.002)
    assert r["curve"][-1] == pytest.approx(1 - 0.006, abs=2e-5)      # (0.1% + 0.2%) in and out
    assert len(r["trades"]) == 1 and r["trades"][0] < 0
    assert r["fees"] == pytest.approx(0.002, abs=2e-5) and r["slippage"] == pytest.approx(0.004, abs=2e-5)


def test_short_gains_when_price_falls():
    r = bt.simulate(series([100, 100, 90, 90]), [-1, -1, -1, -1], fee=0)
    assert r["curve"][-1] == pytest.approx(1.1)


def test_positive_funding_costs_longs_and_pays_shorts():
    f = [0.0, 0.01, 0.01, 0.01]
    long_ = bt.simulate(series([100] * 4, f), [1] * 4, fee=0)
    short = bt.simulate(series([100] * 4, f), [-1] * 4, fee=0)
    assert long_["curve"][-1] == pytest.approx(0.97) and long_["funding"] == pytest.approx(0.03)
    assert short["curve"][-1] == pytest.approx(1.03) and short["funding"] == pytest.approx(-0.03)


def test_leveraged_long_is_liquidated_and_stays_at_zero():
    s = series([100, 100, 60, 200])
    s["l"][2] = 40
    r = bt.simulate(s, [1] * 4, fee=0, leverage=2)
    assert r["liquidated"] and r["curve"][2:] == [0.0, 0.0]


def test_funding_is_summed_into_the_bar_it_was_paid_in():
    day = 86_400_000
    funding = [{"t": 0, "rate": 0.1}, {"t": 3_600_000, "rate": 0.2}, {"t": day + 5, "rate": 0.5}]
    assert bt.align_funding([0, day, 2 * day], funding, day) == pytest.approx([0.3, 0.5, 0.0])


def test_breakout_goes_long_on_new_high_and_out_on_exit_low():
    closes = [100] * 25 + [105] + [104] * 10 + [90]
    pos = bt.rule_breakout(series(closes), bpd=1, entry_d=20, exit_d=10)
    assert pos[24] == 0 and pos[25] == 1 and pos[35] == 1 and pos[36] != 1


def test_funding_fade_shorts_crowded_longs():
    f = [0.0] * 3 + [0.0012] * 3          # 2 bars a day: 0.24% a day = about 88% a year
    pos = bt.rule_funding_fade(series([100] * 6, f), bpd=2)
    assert pos[2] == 0 and pos[4] == -1


def test_portfolio_splits_equally_and_drawdown():
    a = {"curve": [1, 2], "fees": 0, "funding": 0, "slippage": 0, "trades": [1.0], "exposure": 1, "liquidated": False}
    b = {"curve": [1, 0.5], "fees": 0, "funding": 0, "slippage": 0, "trades": [-0.5], "exposure": 0, "liquidated": False}
    p = bt.portfolio([a, b])
    assert p["curve"] == [1, 1.25] and p["exposure"] == 0.5
    assert bt.max_drawdown([1, 2, 1, 3]) == pytest.approx(-0.5)
