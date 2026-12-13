"""Futures: margin not full price, points x multiplier P/L, long and short, fees, sessions, stops, margin call."""
from datetime import datetime, timezone

import pytest

from trader import db, engine, futures, ledger
from tests.conftest import quote


def fq(sym, price, clock):
    return {**quote(sym, price, clock, kind="FUTURE", exch="CME"), "symbol": sym}


def acct(con, clock, cash, plan="aggressive"):
    from tests.test_ledger_rules import make_experiment
    return make_experiment(con, clock, cash, plan=plan, trades=20)


def test_long_micro_sp500_pnl_and_fees(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000)
        o = engine.place_future(con, exp, plan, "BUY", "/MES", fq("/MES", 7700, clock), "user_order", contracts=1)
        pf = ledger.portfolio(con, exp["id"])
        assert o["status"] == "FILLED" and pf["cash"] == pytest.approx(10_000 - 0.85)   # only fees move cash
        ledger.upsert_marks(con, {"/MES": fq("/MES", 7720, clock)})
        pf = ledger.portfolio(con, exp["id"])
        assert pf["positions"][0]["pnl"] == pytest.approx((7720 - 7700.25) * 5, abs=0.01)   # 1 tick slippage
        c = engine.place_future(con, exp, plan, "SELL", "/MES", fq("/MES", 7720, clock), "user_order")
        pf2 = ledger.portfolio(con, exp["id"])
    assert c["status"] == "FILLED" and pf2["positions"] == []
    assert pf2["equity"] == pytest.approx(10_000 - 1.70 + c["realized_pnl"], abs=0.01)
    assert c["realized_pnl"] == pytest.approx((7719.75 - 7700.25) * 5, abs=0.01)   # 19.5 points x $5


def test_short_micro_bitcoin_profits_when_btc_falls(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000)
        engine.place_future(con, exp, plan, "SHORT", "/MBT", fq("/MBT", 84_000, clock), "user_order", contracts=1)
        c = engine.place_future(con, exp, plan, "COVER", "/MBT", fq("/MBT", 80_000, clock), "user_order")
    assert c["realized_pnl"] == pytest.approx((83_995 - 80_005) * 0.1, abs=0.01)   # ~$399


def test_margin_required_and_plan_permission(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 2_000)
        big = engine.place_future(con, exp, plan, "BUY", "/ES", fq("/ES", 7700, clock), "user_order", contracts=1)
        exp2, plan2 = acct(con, clock, 50_000, plan="moderate")
        bot = engine.place_future(con, exp2, plan2, "BUY", "/MES", fq("/MES", 7700, clock), "model", 0.9)
    assert "Margin for whole contracts" in big["message"]        # /ES needs ~$24,000
    assert "Plan allows futures" in bot["message"]


def test_bot_sizing_uses_quarter_of_equity(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 20_000)
        o = engine.place_future(con, exp, plan, "BUY", "/MES", fq("/MES", 7700, clock), "model", 0.9)
    assert o["status"] == "FILLED" and o["qty"] == 2               # 25% x $20,000 = $5,000 -> 2 x $2,400


def test_session_hours():
    et = lambda y, m, d, h: datetime(y, m, d, h, tzinfo=timezone.utc)  # noqa: E731
    assert futures.session_open(et(2026, 9, 24, 3))        # Wed 11 pm ET: open
    assert not futures.session_open(et(2026, 9, 24, 21, ))  # Thu 5-6 pm ET break
    assert not futures.session_open(et(2026, 9, 26, 16))    # Saturday
    assert futures.session_open(et(2026, 9, 27, 23))        # Sunday 7 pm ET


def test_futures_stop_at_half_margin(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000)
        engine.place_future(con, exp, plan, "BUY", "/MES", fq("/MES", 7700, clock), "user_order", contracts=1)
        hits = engine.run_future_exits(con, exp, plan, {"/MES": fq("/MES", 7450, clock)})   # -250 pts x $5 = -$1,250
    assert hits and hits[0]["reason"] == "stop" and hits[0]["order"]["status"] == "FILLED"
