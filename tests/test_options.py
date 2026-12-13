"""Simulated long calls/puts: pricing, whole contracts, budgets, exits, expiration."""
from datetime import date

import pytest

from trader import db, engine, ledger, options, rules
from tests.conftest import quote


def test_black_scholes_sanity():
    call = options.black_scholes(100, 100, 30 / 365, 0.3, 0.04, "C")
    put = options.black_scholes(100, 100, 30 / 365, 0.3, 0.04, "P")
    assert 3.0 < call["price"] < 4.2 and 3.0 < put["price"] < 4.0   # ATM ~1 month ~ 3.4-3.6
    assert 0.5 < call["delta"] < 0.6 and -0.5 < put["delta"] < -0.4
    assert call["theta_day"] < 0                                      # time decay costs the buyer
    assert options.black_scholes(110, 100, 0, 0.3, 0.04, "C")["price"] == 10


def test_contract_choice(clock):
    sym = options.choose_contract("AAPL", "C", 337.02, date(2026, 9, 24))
    p = options.parse(sym)
    assert p["strike"] == 335 and p["right"] == "C" and p["expiry"].weekday() == 4
    assert 28 <= (p["expiry"] - date(2026, 9, 24)).days <= 34


def exp_plan(con, clock, cash, plan):
    from tests.test_ledger_rules import make_experiment
    return make_experiment(con, clock, cash, plan=plan, trades=10)


def test_buy_call_whole_contracts_within_budget(fresh_db, clock, monkeypatch):
    monkeypatch.setattr(options, "volatility", lambda u: 0.30)
    with db.session() as con:
        exp, plan = exp_plan(con, clock, 10_000, "aggressive")
        o = engine.place_option(con, exp, plan, "BUY", "XYZ C", quote("XYZ", 50, clock), "manual")
        pf = ledger.portfolio(con, exp["id"])
    assert o["status"] == "FILLED"
    per_contract = o["option_quote"]["ask"] * 100
    assert o["qty"] == int(1000 // per_contract) >= 1            # 10% of $10k budget, whole contracts
    fees = o["qty"] * options.fee_per_contract(o["symbol"])            # ~$0.04/contract regulatory fee
    assert pf["cash"] == pytest.approx(10_000 - o["qty"] * per_contract - fees, abs=0.01)
    assert pf["equity"] < 10_000                                  # paid the spread


def test_small_account_cannot_afford_contract(fresh_db, clock, monkeypatch):
    monkeypatch.setattr(options, "volatility", lambda u: 0.30)
    with db.session() as con:
        exp, plan = exp_plan(con, clock, 500, "aggressive")
        o = engine.place_option(con, exp, plan, "BUY", "MSFT C", quote("MSFT", 500, clock), "manual")
    assert o["status"] == "REJECTED" and "whole contract" in o["message"]


def test_conservative_blocks_options_and_crypto_has_none(fresh_db, clock):
    with db.session() as con:
        exp, plan = exp_plan(con, clock, 50_000, "conservative")
        o = engine.place_option(con, exp, plan, "BUY", "MSFT C", quote("MSFT", 500, clock), "manual")
        exp2, plan2 = exp_plan(con, clock, 50_000, "aggressive")
        c = engine.place_option(con, exp2, plan2, "BUY", "BTC-USD C",
                                quote("BTC-USD", 80000, clock, kind="CRYPTOCURRENCY", exch="CCC"), "manual")
    assert "Options allowed" in o["message"] and "Option available" in c["message"]


def test_option_stop_and_expiration(fresh_db, clock, monkeypatch):
    monkeypatch.setattr(options, "volatility", lambda u: 0.30)
    with db.session() as con:
        exp, plan = exp_plan(con, clock, 20_000, "aggressive")
        buy = engine.place_option(con, exp, plan, "BUY", "XYZ C", quote("XYZ", 50, clock), "manual")
        assert buy["status"] == "FILLED"
        sym = buy["symbol"]
        hits = engine.run_option_exits(con, exp, plan, {"XYZ": quote("XYZ", 44, clock)})   # -12% stock: call collapses
        assert hits and hits[0]["order"]["status"] == "FILLED" and "stop" in hits[0]["reason"]
        assert sym not in ledger.positions(con, exp["id"])
        clock.set(2026, 9, 25, 14, 0)  # next day (the call's loss tripped today's 5% loss breaker, correctly)
        buy2 = engine.place_option(con, exp, plan, "BUY", "XYZ P", quote("XYZ", 50, clock), "manual")
        assert buy2["status"] == "FILLED"
        clock.set(2026, 11, 2, 15, 0)  # after expiry
        settled = engine.run_option_exits(con, exp, plan, {"XYZ": quote("XYZ", 48, clock)})
        pos = ledger.positions(con, exp["id"])
    assert settled and settled[0]["reason"] == "expiration" and buy2["symbol"] not in pos
    strike = options.parse(buy2["symbol"])["strike"]
    assert settled[0]["realized_pnl"] == pytest.approx((strike - 48) * 100 * buy2["qty"] - buy2["notional"], abs=0.05)


def test_trim_sells_half(fresh_db, clock):
    with db.session() as con:
        from tests.test_ledger_rules import make_experiment
        exp, plan = make_experiment(con, clock, 0, holdings=[{"symbol": "MSFT", "qty": 1, "avg_cost": 400}], prices={"MSFT": 500})
        o = engine.place(con, exp, plan, rules.Intent("SELL", "MSFT", "manual", fraction=0.5), quote("MSFT", 500, clock))
        left = ledger.positions(con, exp["id"])["MSFT"]["qty"]
    assert o["status"] == "FILLED" and left == pytest.approx(0.5)


def test_index_options_use_index_level_and_fees(fresh_db, clock, monkeypatch):
    monkeypatch.setattr(options, "volatility", lambda u: 0.18)
    idx = {**quote("^GSPC", 7700, clock, kind="INDEX", exch="SNP"), "symbol": "^GSPC"}
    with db.session() as con:
        exp, plan = exp_plan(con, clock, 50_000, "aggressive")
        o = engine.place_option(con, exp, plan, "BUY", "XSP C", idx, "user_order", contracts=1)
    p = options.parse(o["symbol"])
    assert p["underlying"] == "XSP" and p["strike"] == 770                 # XSP = S&P 500 / 10
    assert o["status"] == "FILLED" and options.fee_per_contract(o["symbol"]) == pytest.approx(0.64)
    assert "cash-settled" in options.describe(o["symbol"])
