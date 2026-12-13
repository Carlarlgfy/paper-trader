"""Technical indicators and measured-odds setups on synthetic data with known answers."""
import math
import random

from trader import setups, ta


def bars_from(closes, spread=0.002):
    return [{"t": str(i), "o": c * (1 - spread / 2), "h": c * (1 + spread), "l": c * (1 - spread), "c": c, "v": 1000 + i}
            for i, c in enumerate(closes)]


def test_rsi_extremes_and_midpoint():
    assert ta.rsi([float(i) for i in range(1, 40)]) == 100.0            # only gains
    assert ta.rsi([float(40 - i) for i in range(40)]) < 1.0              # only losses
    zig = [100 + (1 if i % 2 else -1) for i in range(60)]
    assert 45 < ta.rsi(zig) < 55                                        # balanced


def test_bollinger_and_atr():
    flat = [100.0] * 30
    assert ta.bollinger(flat)["bandwidth_pct"] == 0
    b = bars_from([100.0] * 40, spread=0.01)
    assert math.isclose(ta.atr(b), 2.0, rel_tol=0.05)                   # high-low = 2% of 100


def test_uptrend_reads_bullish():
    closes = [100 * (1.003 ** i) for i in range(300)]
    t = ta.analyze(bars_from(closes), bars_from([80 * (1.01 ** i) for i in range(200)], 0.01))
    assert t["regime"].startswith("trending up") and t["trend_by_timeframe"]["15m"] == "up"
    assert t["signals"]["composite"] > 20 and t["signals"]["label"] in ("buy", "strong buy")
    assert t["donchian_ensemble"] > 0.5


def test_setup_odds_favor_the_trend():
    random.seed(3)
    closes, p = [], 100.0
    for i in range(300):
        p *= 1 + 0.004 + random.gauss(0, 0.01)
        closes.append(p)
    daily = bars_from(closes, 0.012)
    s = setups.setup("TEST-USD", {"price": closes[-1], "instrument_type": "CRYPTOCURRENCY"}, daily, {}, True, False)
    long, short = s["directions"]["long"], s["directions"]["short"]
    assert long["samples"] > 30 and long["p_target"] > short["p_target"]
    assert long["move_ev_pct"] > short["move_ev_pct"] and s["best"]["direction"] == "long"
    assert "spot" in long["instruments"] and "short_sale" not in short["instruments"]   # no spot shorting crypto


def test_kelly_agrees_with_expected_value():
    from trader import setups
    good = [(0.35, 0.06), (0.25, -0.04), (0.40, 0.004)]      # EV = +1.26%
    bad = [(0.15, 0.06), (0.45, -0.04), (0.40, -0.004)]      # EV = -1.06%
    assert setups.kelly(good) > 0 and setups.kelly(bad) == 0
    assert setups.kelly(good, cost=0.02) == 0                 # costs larger than the edge -> no bet
