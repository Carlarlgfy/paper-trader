"""Hyperliquid perps (simulated): fills at bid/ask plus fee, P/L, margin, funding, stops, liquidation, the bot's route."""
import json
from datetime import timedelta

import pytest

from tests.test_pipeline_web import fakes  # noqa: F401  (the fake quotes and models for a full cycle)
from trader import assets, db, engine, experiments, ledger, perps, pipeline


def pq(price, clock, spread=0.0, coin="BTC", max_lev=40, dec=5):
    return {"symbol": "HL:" + coin, "price": price, "quote_ts": clock().isoformat(), "bid": price - spread / 2,
            "ask": price + spread / 2, "instrument_type": "PERP", "max_leverage": max_lev, "sz_decimals": dec}


def hl_account(con, cash=1000.0, plan="moderate", trades=4):
    exp_id = experiments.create(con, {"name": "HL", "cash": cash, "holdings": [], "plan": plan, "account_mode": "cash",
                                      "target_value": cash * 1.1, "target_date": "2026-10-30",
                                      "max_trades_per_day": trades, "focus": "hyperliquid"}, {})
    exp = dict(con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone())
    return exp, engine.active_plan(con, exp)


def test_long_round_trip_fills_at_ask_and_bid_with_fees(fresh_db, clock):
    with db.session() as con:
        exp, plan = hl_account(con)
        o = engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock, 0.2), "user_order", amount=500, leverage=2)
        pos = ledger.portfolio(con, exp["id"])["positions"][0]
        c = engine.place_perp(con, exp, plan, "SELL", "HL:BTC", pq(110, clock, 0.2), "user_order")
        pf = ledger.portfolio(con, exp["id"])
    assert o["status"] == "FILLED" and o["qty"] == 5 and o["price"] == pytest.approx(100.1)
    assert pos["leverage"] == 2 and pos["margin"] == pytest.approx(250.25) and pos["pnl"] == pytest.approx(-0.5)
    assert pos["value"] == pytest.approx(-0.5) and assets.asset_class(pos["symbol"]) == "perps"
    assert c["realized_pnl"] == pytest.approx(5 * (109.9 - 100.1))
    fees = 5 * 100.1 * 0.00045 + 5 * 109.9 * 0.00045
    assert pf["positions"] == [] and pf["equity"] == pytest.approx(1000 + 49.0 - fees, abs=0.01)


def test_short_profits_when_price_falls(fresh_db, clock):
    with db.session() as con:
        exp, plan = hl_account(con)
        engine.place_perp(con, exp, plan, "SHORT", "HL:ETH", pq(2000, clock, coin="ETH", dec=4), "user_order", amount=400)
        c = engine.place_perp(con, exp, plan, "COVER", "HL:ETH", pq(1900, clock, coin="ETH", dec=4), "user_order")
    assert c["status"] == "FILLED" and c["realized_pnl"] == pytest.approx(0.2 * 100)


def test_rules_block_small_overleveraged_unfunded_and_opposite_orders(fresh_db, clock):
    with db.session() as con:
        exp, plan = hl_account(con, cash=100)
        tiny = engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "user_order", amount=5)
        lev = engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "user_order", amount=50, leverage=10)
        broke = engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "user_order", amount=300)
        engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "user_order", amount=50)
        flip = engine.place_perp(con, exp, plan, "SHORT", "HL:BTC", pq(100, clock), "user_order", amount=20)
        nothing = engine.place_perp(con, exp, plan, "COVER", "HL:BTC", pq(100, clock), "user_order")
    assert "Minimum order" in tiny["message"]
    assert "Leverage allowed" in lev["message"]            # the simulator caps leverage at 5x
    assert "Margin available" in broke["message"]          # $300 at 1x needs $300 of a $100 account
    assert "One direction at a time" in flip["message"] and "Position to close" in nothing["message"]


def test_bot_order_sized_from_equity_and_needs_confidence(fresh_db, clock):
    with db.session() as con:
        exp, plan = hl_account(con, cash=1000)
        weak = engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "model", 0.5, size_pct=0.1)
        ok = engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "model", 0.9, size_pct=0.5)
    assert "Confidence bar" in weak["message"]
    assert ok["status"] == "FILLED" and ok["notional"] == pytest.approx(200)   # capped at Moderate's 20% of equity


def test_funding_charges_longs_hourly_and_only_once(fresh_db, clock):
    calls = []

    def history(coin, start_ms, end_ms):
        calls.append(coin)
        t0 = clock() - timedelta(minutes=150)
        return [{"t": (t0 + timedelta(hours=h)).isoformat(), "rate": 0.0001} for h in range(3)]

    with db.session() as con:
        exp, plan = hl_account(con)
        engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "user_order", amount=500)
        before = ledger.cash_state(con, exp["id"])["cash"]
        assert perps.accrue_funding(con, exp["id"], history) == []        # less than an hour held
        clock.value += timedelta(hours=3)
        paid = perps.accrue_funding(con, exp["id"], history)
        again = perps.accrue_funding(con, exp["id"], history)
        after = ledger.cash_state(con, exp["id"])["cash"]
    assert paid[0]["hours"] == 3 and after == pytest.approx(before - 5 * 100 * 0.0001 * 3, abs=0.01)
    assert again == []


def test_liquidation_price_and_exits(fresh_db, clock):
    assert perps.liquidation_price(1, 100, 5, 40) == pytest.approx(100 * 0.8 / (1 - 0.5 / 40))
    assert perps.liquidation_price(-1, 100, 5, 40) == pytest.approx(100 * 1.2 / (1 + 0.5 / 40))
    with db.session() as con:
        exp, plan = hl_account(con)
        engine.place_perp(con, exp, plan, "BUY", "HL:BTC", pq(100, clock), "user_order", amount=1000, leverage=5)
        assert engine.run_perp_exits(con, exp, plan, {"HL:BTC": pq(99, clock)}) == []
        liq = engine.run_perp_exits(con, exp, plan, {"HL:BTC": pq(80, clock)})
        engine.place_perp(con, exp, plan, "SHORT", "HL:ETH", pq(100, clock, coin="ETH"), "user_order", amount=100)
        stop = engine.run_perp_exits(con, exp, plan, {"HL:ETH": pq(106, clock, coin="ETH")})   # Moderate: 5% stop
    assert liq[0]["reason"].startswith("Liquidated") and liq[0]["order"]["status"] == "FILLED"
    assert stop[0]["reason"].startswith("Stop-loss") and stop[0]["order"]["status"] == "FILLED"


def test_hyperliquid_portfolio_starts_from_cash_only():
    base = {"cash": 100, "plan": "moderate", "focus": "hyperliquid"}
    with pytest.raises(ValueError, match="cash only"):
        experiments.validate({**base, "holdings": [{"symbol": "BTC", "asset": "crypto", "qty": 1}]})
    with pytest.raises(ValueError, match="one-trade"):
        experiments.validate({**base, "plan": "one_shot"})
    assert experiments.validate(base)["focus"] == "hyperliquid"


def test_bot_steps_on_a_coin_become_perp_orders(fresh_db, clock):
    with db.session() as con:
        exp, plan = hl_account(con, cash=1000)
        buy = {"action": "BUY", "symbol": "BTC-USD", "verdict": "AGREE", "confidence": 0.9, "reason": "trend",
               "size_pct": 0.1}
        o = pipeline._execute_step(con, "c1", exp["id"], plan, buy, {"HL:BTC": pq(100, clock)}, {}, False, hl=True)
        held = {"BTC-USD": {"qty": 1.0, "value": 100.0}}
        sell = {"action": "SELL", "symbol": "BTC-USD", "verdict": "AGREE", "confidence": 0.9, "reason": "done"}
        s = pipeline._execute_step(con, "c2", exp["id"], plan, sell, {"HL:BTC": pq(101, clock)}, held, False, hl=True)
        d = con.execute("SELECT symbol FROM decisions WHERE id=?", (buy["decision_id"],)).fetchone()
        pf = ledger.portfolio(con, exp["id"])
    assert o["status"] == "FILLED" and o["symbol"] == "HL:BTC" and o["notional"] == pytest.approx(100)
    assert d["symbol"] == "BTC-USD"                       # decisions stay under the coin the models discussed
    assert s["status"] == "FILLED" and pf["positions"] == []


def test_full_cycle_on_a_hyperliquid_portfolio_trades_the_perp(fakes, monkeypatch, clock):
    from fastapi.testclient import TestClient

    from tests.test_pipeline_web import create
    from trader import hl_data, universe, web
    monkeypatch.setattr(universe, "scan", lambda *a, **k: {
        "crypto": [{"symbol": "BTC-USD", "score": 1, "why": "mover"}, {"symbol": "XYZ-USD", "score": 1, "why": "mover"}],
        "stock_up": [], "stock_down": [], "errors": [], "universe": {}})
    monkeypatch.setattr(perps, "markets", lambda force=False: {"BTC": {
        "mark": 101.0, "mid": 101.0, "funding_hourly": 0.0000125, "open_interest": 10.0, "day_volume_usd": 5e9,
        "prev_day_px": 100.0, "max_leverage": 40, "sz_decimals": 5}})
    monkeypatch.setattr(hl_data, "book", lambda c: {"bid": 100.95, "ask": 101.05, "mid": 101.0, "ts": clock().isoformat()})
    fakes["answers"]["strategist"]["steps"] = [{"symbol": "BTC-USD", "action": "BUY", "confidence": 0.8,
                                                "reason": "Uptrend.", "evidence_ids": [], "hold_days": 10}]
    create(TestClient(web.app), cash=1000, focus="hyperliquid")
    out = pipeline.run_cycle("manual")
    step = out["plan"]["steps"][0]
    with db.session() as con:
        pf = ledger.portfolio(con, 1)
        stop = con.execute("SELECT symbol FROM position_stops").fetchall()
        shortlist = json.loads(con.execute("SELECT evidence_snapshot FROM cycles").fetchone()[0])["shortlist"]
    assert out["status"] == "ok" and step["status"] == "FILLED", step
    assert "BTC-USD" in shortlist and "XYZ-USD" not in shortlist     # Hyperliquid doesn't list XYZ: never analyzed
    assert [p["symbol"] for p in pf["positions"]] == ["HL:BTC"] and pf["positions"][0]["avg_cost"] == pytest.approx(101.05)
    assert all(r["symbol"] != "BTC-USD" for r in stop)                           # stops are filed under the perp
