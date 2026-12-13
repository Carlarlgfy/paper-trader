"""Limit / stop / stop-limit / trailing-stop orders, good-for-day expiry, and recurring buys."""
import pytest

from trader import db, engine, ledger, orders
from tests.conftest import quote


def setup(con, clock, cash=1000, holdings=None):
    from tests.test_ledger_rules import make_experiment
    return make_experiment(con, clock, cash, holdings=holdings or [], plan="moderate",
                           prices={h["symbol"]: h["avg_cost"] for h in (holdings or [])})


def test_user_market_order_uses_requested_dollars(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock)
        o = orders.submit(con, exp, plan, {"symbol": "AAPL", "side": "BUY", "amount": 750}, quote("AAPL", 100, clock))
    assert o["status"] == "FILLED" and o["notional"] == 750.0   # not capped by the plan's 20% size limit


def test_limit_buy_waits_then_fills_at_or_below_limit(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock)
        o = orders.submit(con, exp, plan, {"symbol": "AAPL", "side": "BUY", "amount": 100, "order_type": "limit",
                                           "limit_price": 95}, quote("AAPL", 100, clock))
        assert o["status"] == "OPEN"
        assert orders.process(con, exp, plan, {"AAPL": quote("AAPL", 98, clock)}, True) == []
        out = orders.process(con, exp, plan, {"AAPL": quote("AAPL", 94.5, clock)}, True)
        row = db.row(con, "SELECT * FROM orders WHERE id=?", (o["id"],))
    assert out[0]["status"] == "FILLED" and row["price"] <= 95 and row["notional"] == 100


def test_stop_loss_order(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock, 0, [{"symbol": "MSFT", "qty": 2, "avg_cost": 100}])
        stop = orders.submit(con, exp, plan, {"symbol": "MSFT", "side": "SELL", "order_type": "stop", "stop_price": 90,
                                              "time_in_force": "gtc"}, quote("MSFT", 100, clock))
        assert orders.process(con, exp, plan, {"MSFT": quote("MSFT", 95, clock)}, True) == []
        out = orders.process(con, exp, plan, {"MSFT": quote("MSFT", 89, clock)}, True)
        held = ledger.positions(con, exp["id"])
    assert out[0]["id"] == stop["id"] and out[0]["status"] == "FILLED" and held == {}


def test_trailing_stop_follows_peak(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock, 0, [{"symbol": "NVDA", "qty": 1, "avg_cost": 100}])
        o = orders.submit(con, exp, plan, {"symbol": "NVDA", "side": "SELL", "order_type": "trailing_stop", "trail_pct": 10,
                                           "time_in_force": "gtc"}, quote("NVDA", 100, clock))
        assert orders.process(con, exp, plan, {"NVDA": quote("NVDA", 130, clock)}, True) == []
        assert orders.process(con, exp, plan, {"NVDA": quote("NVDA", 118, clock)}, True) == []   # 118 > 117
        out = orders.process(con, exp, plan, {"NVDA": quote("NVDA", 116, clock)}, True)
    assert out[0]["id"] == o["id"] and out[0]["status"] == "FILLED"


def test_stop_limit_converts_then_fills(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock, 0, [{"symbol": "AMD", "qty": 1, "avg_cost": 100}])
        o = orders.submit(con, exp, plan, {"symbol": "AMD", "side": "SELL", "order_type": "stop_limit", "stop_price": 95,
                                           "limit_price": 94, "time_in_force": "gtc"}, quote("AMD", 100, clock))
        assert orders.process(con, exp, plan, {"AMD": quote("AMD", 93, clock)}, True) == []   # stop hit, but bid < 94
        assert db.row(con, "SELECT order_type FROM orders WHERE id=?", (o["id"],))["order_type"] == "limit"
        out = orders.process(con, exp, plan, {"AMD": quote("AMD", 94.2, clock)}, True)
    assert out[0]["status"] == "FILLED"


def test_good_for_day_expires_after_close(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock)
        o = orders.submit(con, exp, plan, {"symbol": "AAPL", "side": "BUY", "amount": 50, "order_type": "limit",
                                           "limit_price": 10}, quote("AAPL", 100, clock))
        clock.set(2026, 9, 24, 20, 30)  # 4:30 pm ET
        out = orders.process(con, exp, plan, {}, False)
    assert out == [{"id": o["id"], "status": "EXPIRED"}]


def test_cannot_sell_what_you_dont_own(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock)
        with pytest.raises(ValueError):
            orders.submit(con, exp, plan, {"symbol": "TSLA", "side": "SELL", "qty": 1}, quote("TSLA", 200, clock))


def test_recurring_buy_runs_and_reschedules(fresh_db, clock):
    with db.session() as con:
        exp, plan = setup(con, clock)
        rid = orders.add_recurring(con, exp["id"], "SPY", 25, "weekly")
        out = orders.run_recurring(con, exp, plan, {"SPY": quote("SPY", 600, clock)}, True)
        again = orders.run_recurring(con, exp, plan, {"SPY": quote("SPY", 600, clock)}, True)
        r = db.row(con, "SELECT * FROM recurring WHERE id=?", (rid,))
    assert out[0]["status"] == "FILLED" and again == [] and r["next_run"] == "2026-10-01"
