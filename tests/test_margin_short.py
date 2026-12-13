"""Margin account: 2x buying power, short selling, short stop-loss, margin calls, interest and borrow fees."""
import pytest

from trader import db, engine, ledger, margin, rules
from tests.conftest import quote


def acct(con, clock, cash, plan="aggressive", mode="margin", holdings=None):
    from tests.test_ledger_rules import make_experiment
    return make_experiment(con, clock, cash, plan=plan, mode=mode, trades=20, holdings=holdings or [],
                           prices={h["symbol"]: h["avg_cost"] for h in (holdings or [])})


def test_margin_doubles_stock_buying_power_but_not_crypto(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000)
        stock = engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "manual", amount=18_000), quote("AAPL", 100, clock))
        coin = engine.place(con, exp, plan, rules.Intent("BUY", "BTC-USD", "manual", amount=500),
                            quote("BTC-USD", 80_000, clock, kind="CRYPTOCURRENCY", exch="CCC"))
        pf = ledger.portfolio(con, exp["id"])
    assert stock["status"] == "FILLED" and pf["cash"] < 0          # borrowed ~$8,000
    assert coin["status"] == "REJECTED" and "Buying power" in coin["message"]   # crypto needs cash


def test_short_profit_when_price_falls(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000)
        s = engine.place(con, exp, plan, rules.Intent("SHORT", "TSLA", "manual", amount=2_000), quote("TSLA", 200, clock))
        assert s["status"] == "FILLED"
        pos = ledger.positions(con, exp["id"])["TSLA"]
        assert pos["qty"] < 0 and pos["side"] == "short"
        ledger.upsert_marks(con, {"TSLA": quote("TSLA", 180, clock)})
        pf = ledger.portfolio(con, exp["id"])
        assert pf["positions"][0]["pnl"] > 190                        # ~10 shares x $20
        c = engine.place(con, exp, plan, rules.Intent("COVER", "TSLA", "manual"), quote("TSLA", 180, clock))
        pf2 = ledger.portfolio(con, exp["id"])
    assert c["status"] == "FILLED" and c["realized_pnl"] > 190 and pf2["positions"] == []
    assert pf2["equity"] == pytest.approx(10_000 + c["realized_pnl"], abs=0.05)


def test_short_needs_margin_and_2000_and_plan(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000, mode="cash")
        a = engine.place(con, exp, plan, rules.Intent("SHORT", "TSLA", "manual", amount=100), quote("TSLA", 200, clock))
        exp2, plan2 = acct(con, clock, 1_500)
        b = engine.place(con, exp2, plan2, rules.Intent("SHORT", "TSLA", "manual", amount=100), quote("TSLA", 200, clock))
        exp3, plan3 = acct(con, clock, 10_000, plan="moderate")
        c = engine.place(con, exp3, plan3, rules.Intent("SHORT", "TSLA", "model", 0.9), quote("TSLA", 200, clock))
        d = engine.place(con, exp3, plan3, rules.Intent("SHORT", "BTC-USD", "manual", amount=100),
                         quote("BTC-USD", 80_000, clock, kind="CRYPTOCURRENCY", exch="CCC"))
    assert "Margin account" in a["message"] and "$2,000 minimum" in b["message"]
    assert "Plan allows shorting" in c["message"] and "Shortable" in d["message"]


def test_short_stop_loss_triggers_on_rise(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000)
        engine.place(con, exp, plan, rules.Intent("SHORT", "TSLA", "manual", amount=1_000), quote("TSLA", 200, clock))
        hits = engine.run_protective_exits(con, exp, plan, {"TSLA": quote("TSLA", 217, clock)})   # +8.5% > 8% stop
    assert hits and hits[0]["side"] == "COVER" and hits[0]["order"]["status"] == "FILLED"


def test_margin_call_liquidates(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 5_000)
        engine.place(con, exp, plan, rules.Intent("BUY", "XYZ", "manual", amount=9_900), quote("XYZ", 100, clock))
        ledger.upsert_marks(con, {"XYZ": quote("XYZ", 60, clock)})   # -40%: equity ~$1,000 vs 25% of $5,940
        pf = ledger.portfolio(con, exp["id"])
        assert margin.summary(pf["cash"], pf["positions"], pf["equity"])["margin_call"] is True  # loan still owed
        hits = engine.margin_check(con, exp, plan, {"XYZ": quote("XYZ", 60, clock)})
    assert hits and hits[0]["order"]["status"] == "FILLED"


def test_margin_call_when_equity_still_above_2000(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 20_000)
        engine.place(con, exp, plan, rules.Intent("BUY", "XYZ", "manual", amount=39_000), quote("XYZ", 100, clock))
        q = quote("XYZ", 62, clock)   # -38%: equity ~$5,200 < 25% x $24,180 = $6,045
        ledger.upsert_marks(con, {"XYZ": q})
        hits = engine.margin_check(con, exp, plan, {"XYZ": q})
        held = ledger.positions(con, exp["id"])
    assert hits and hits[0]["side"] == "SELL" and hits[0]["order"]["status"] == "FILLED" and held == {}


def test_daily_interest_and_borrow_fee(fresh_db, clock):
    with db.session() as con:
        exp, plan = acct(con, clock, 10_000)
        engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "manual", amount=15_000), quote("AAPL", 100, clock))
        clock.set(2026, 9, 27, 14, 0)  # Sunday: 3 calendar days later
        days = engine.accrue_daily(con, exp)
        again = engine.accrue_daily(con, exp)
        charges = db.rows(con, "SELECT kind, amount FROM cash_ledger WHERE experiment_id=? AND kind IN ('interest','borrow_fee')",
                          (exp["id"],))
    assert days == ["2026-09-24", "2026-09-25", "2026-09-26"] and again == []
    interest = -sum(c["amount"] for c in charges if c["kind"] == "interest")
    assert interest == pytest.approx(3 * (5_000 - 1_000) * 0.05 / 360, abs=0.01)   # first $1,000 free (Gold)
