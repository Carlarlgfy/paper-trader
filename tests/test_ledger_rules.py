import json
import random

import pytest

from trader import config, db, engine, experiments, ledger, rules
from tests.conftest import quote


def make_experiment(con, clock, cash=500.0, holdings=None, plan="moderate", mode="cash", trades=None, prices=None,
                    target_date="2026-10-30"):
    prices = prices or {}
    quotes = {s: quote(s, p, clock) for s, p in prices.items()}
    payload = {"name": "Test", "cash": cash, "holdings": holdings or [], "plan": plan, "account_mode": mode,
               "target_value": 1000, "target_date": target_date, "max_trades_per_day": trades}
    exp_id = experiments.create(con, payload, quotes)
    exp = dict(con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone())
    return exp, engine.active_plan(con, exp)


def test_handoff_acceptance_500_cash_plus_quarter_aapl(fresh_db, clock):
    with db.session() as con:
        exp, _ = make_experiment(con, clock, 500, [{"symbol": "AAPL", "qty": 0.25, "avg_cost": 300}],
                                 prices={"AAPL": 337.02, "SPY": 600})
        pf = ledger.portfolio(con, exp["id"])
    assert pf["cash"] == 500
    assert pf["positions_value"] == pytest.approx(0.25 * 337.02)
    assert pf["equity"] == pytest.approx(500 + 84.255)
    assert exp["starting_equity"] == pytest.approx(584.255)
    assert pf["unrealized_pnl"] == pytest.approx(0.25 * 37.02)


def test_new_experiment_archives_old_one_and_keeps_history(fresh_db, clock):
    with db.session() as con:
        first, plan = make_experiment(con, clock, prices={"MSFT": 500})
        engine.place(con, first, plan, rules.Intent("BUY", "MSFT", "manual"), quote("MSFT", 500, clock))
        second, _ = make_experiment(con, clock, cash=100)
        statuses = {r["id"]: r["status"] for r in con.execute("SELECT id, status FROM experiments")}
        orders_first = con.execute("SELECT COUNT(*) FROM orders WHERE experiment_id=?", (first["id"],)).fetchone()[0]
    assert statuses == {first["id"]: "archived", second["id"]: "active"}
    assert orders_first == 1


def test_buy_fill_includes_spread_and_reconciles(fresh_db, clock):
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 500, prices={"MSFT": 500})
        order = engine.place(con, exp, plan, rules.Intent("BUY", "MSFT", "model", 0.9), quote("MSFT", 500, clock))
        pf = ledger.portfolio(con, exp["id"])
    assert order["status"] == "FILLED"
    assert order["notional"] == 100.0                       # 20% of $500 (moderate plan)
    assert order["price"] == pytest.approx(500 * 1.0005)    # 5 bps against us for a stock
    assert pf["cash"] == 400.0
    assert pf["equity"] == pytest.approx(400 + order["qty"] * 500)
    assert pf["equity"] < 500                               # spread is a real cost


def test_trade_on_holiday_is_queued_then_rechecked(fresh_db, clock):
    clock.set(2026, 11, 26, 16, 0)  # Thanksgiving, 11:00 ET
    with db.session() as con:
        exp, plan = make_experiment(con, clock, prices={"MSFT": 500}, target_date="2026-12-31")
        order = engine.place(con, exp, plan, rules.Intent("BUY", "MSFT", "manual"), quote("MSFT", 500, clock))
        assert order["status"] == "QUEUED"
        assert ledger.portfolio(con, exp["id"])["cash"] == 500
        clock.set(2026, 11, 27, 14, 45)  # next day 9:45 ET (early-close day)
        filled = engine.process_queued(con, exp, plan, {"MSFT": quote("MSFT", 505, clock)})
    assert filled[0]["status"] == "FILLED"


def test_cash_account_cannot_reuse_unsettled_proceeds(fresh_db, clock):
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 100, plan="aggressive", trades=10,
                                    holdings=[{"symbol": "MSFT", "qty": 0.2, "avg_cost": 400}],
                                    prices={"MSFT": 500, "AAPL": 300})
        # equity = 100 + 100 = 200; aggressive allows 40% = $80
        sell = engine.place(con, exp, plan, rules.Intent("SELL", "MSFT", "manual"), quote("MSFT", 500, clock))
        assert sell["status"] == "FILLED"
        cash = ledger.cash_state(con, exp["id"])
        assert cash["unsettled"] == pytest.approx(99.95, abs=0.01)
        buy1 = engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "manual"), quote("AAPL", 300, clock))
        assert buy1["notional"] == 79.98  # 40% of $199.95 equity (the sale's spread cost $0.05)
        buy2 = engine.place(con, exp, plan, rules.Intent("BUY", "NVDA", "manual"), quote("NVDA", 150, clock))
        # $20.02 settled left; the $99.95 of sale proceeds is unavailable until tomorrow
        assert buy2["status"] == "FILLED" and buy2["notional"] == 20.02
        buy3 = engine.place(con, exp, plan, rules.Intent("BUY", "AMD", "manual"), quote("AMD", 150, clock))
        assert buy3["status"] == "REJECTED"
        assert "Buying power" in buy3["message"]
        clock.set(2026, 9, 25, 14, 0)  # next trading day: proceeds settled
        buy4 = engine.place(con, exp, plan, rules.Intent("BUY", "AMD", "manual"), quote("AMD", 150, clock))
        assert buy4["status"] == "FILLED"


def test_limited_margin_can_use_unsettled_proceeds(fresh_db, clock):
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 0, plan="aggressive", mode="limited_margin",
                                    holdings=[{"symbol": "MSFT", "qty": 0.2, "avg_cost": 400}],
                                    prices={"MSFT": 500})
        engine.place(con, exp, plan, rules.Intent("SELL", "MSFT", "manual"), quote("MSFT", 500, clock))
        buy = engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "manual"), quote("AAPL", 300, clock))
    assert buy["status"] == "FILLED"


def test_daily_cap_blocks_trades_but_not_stop_loss(fresh_db, clock):
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 1000, plan="conservative", trades=3,
                                    holdings=[{"symbol": "NVDA", "qty": 1, "avg_cost": 200}],
                                    prices={"NVDA": 200})
        for sym in ("AAPL", "MSFT", "AMD"):
            assert engine.place(con, exp, plan, rules.Intent("BUY", sym, "model", 0.9), quote(sym, 100, clock))["status"] == "FILLED"
        fourth = engine.place(con, exp, plan, rules.Intent("BUY", "META", "model", 0.9), quote("META", 100, clock))
        mine = engine.place(con, exp, plan, rules.Intent("BUY", "META", "manual"), quote("META", 100, clock))
        assert mine["status"] == "FILLED"  # the user's own order isn't limited by the bot's cap
        assert fourth["status"] == "REJECTED" and "Daily trade limit" in fourth["message"]
        hits = engine.run_protective_exits(con, exp, plan, {"NVDA": quote("NVDA", 190, clock)})  # -5% < -3% stop
    assert hits and hits[0]["order"]["status"] == "FILLED"


def test_cap_resets_on_eastern_market_day_not_utc(fresh_db, clock):
    clock.set(2026, 9, 24, 19, 30)  # 15:30 ET Thursday
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 1000, plan="conservative", trades=1)
        engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "model", 0.9), quote("AAPL", 100, clock))
        clock.set(2026, 9, 25, 0, 30)   # 20:30 ET Thursday = next UTC day; still Thursday in ET
        assert ledger.filled_trades_today(con, exp["id"]) == 1
        clock.set(2026, 9, 25, 14, 0)   # Friday 10:00 ET
        assert ledger.filled_trades_today(con, exp["id"]) == 0


def test_low_confidence_and_short_selling_rejected(fresh_db, clock):
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 500, plan="moderate")
        low = engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "model", 0.5), quote("AAPL", 100, clock))
        short = engine.place(con, exp, plan, rules.Intent("SELL", "AAPL", "model", 0.99), quote("AAPL", 100, clock))
    assert low["status"] == "REJECTED" and "Confidence" in low["message"]
    assert short["status"] == "REJECTED" and "Must own it to sell" in short["message"]


def test_stale_quote_and_unsupported_instrument_rejected(fresh_db, clock):
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 500)
        stale = quote("AAPL", 100, clock)
        stale["quote_ts"] = "2026-09-24T12:00:00+00:00"   # two hours old
        o1 = engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "manual"), stale)
        idx = quote("^VIX", 17, clock, kind="INDEX", exch="CGI")
        o2 = engine.place(con, exp, plan, rules.Intent("BUY", "^VIX", "manual"), idx)
        penny = quote("PNNY", 0.5, clock)
        o3 = engine.place(con, exp, plan, rules.Intent("BUY", "PNNY", "manual"), penny)
    assert "Fresh price quote" in o1["message"]
    assert "Supported instrument" in o2["message"]
    assert "Share price above $1" in o3["message"]


def test_daily_loss_breaker_blocks_buys(fresh_db, clock):
    clock.set(2026, 9, 24, 12, 0)  # 8:00 ET: create before the open
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 0, plan="moderate",
                                    holdings=[{"symbol": "NVDA", "qty": 10, "avg_cost": 100}], prices={"NVDA": 100})
        clock.set(2026, 9, 24, 15, 0)
        ledger.upsert_marks(con, {"NVDA": quote("NVDA", 96, clock)})  # -4% on the day > 3% breaker
        engine.place(con, exp, plan, rules.Intent("SELL", "NVDA", "manual"), quote("NVDA", 96, clock))
        o = engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "manual"), quote("AAPL", 100, clock))
    assert "Daily loss breaker" in o["message"]


def test_random_orders_always_reconcile(fresh_db, clock):
    rng = random.Random(7)
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 1000, plan="aggressive", mode="limited_margin", trades=20)
        start = ledger.portfolio(con, exp["id"])
        realized = 0.0
        syms = ["AAPL", "MSFT", "NVDA", "AMD"]
        prices = {s: 100.0 for s in syms}
        for _ in range(60):
            s = rng.choice(syms)
            prices[s] *= 1 + rng.uniform(-0.03, 0.03)
            q = quote(s, round(prices[s], 2), clock)
            ledger.upsert_marks(con, {s: q})
            side = rng.choice(["BUY", "SELL"])
            o = engine.place(con, exp, plan, rules.Intent(side, s, "stop_loss" if side == "SELL" else "manual"), q)
            if o.get("realized_pnl") is not None:
                realized += o["realized_pnl"]
            con.execute("UPDATE orders SET filled_at=NULL WHERE id=?", (o["id"],))  # keep the cap from binding
        end = ledger.portfolio(con, exp["id"])
    assert end["equity"] == pytest.approx(end["cash"] + end["positions_value"])
    assert end["equity"] - start["equity"] == pytest.approx(realized + end["unrealized_pnl"] - start["unrealized_pnl"], abs=0.02)
    assert end["cash"] >= 0


def test_migration_keeps_all_v1_rows(legacy_db, clock):
    db.init_db()
    db.init_db()  # idempotent
    with db.session() as con:
        exps = db.rows(con, "SELECT * FROM experiments")
        assert len(exps) == 1 and exps[0]["status"] == "archived"
        for table, n in {"cycles": 4, "model_runs": 10, "decisions": 2, "events": 12, "equity": 5,
                         "data_collections": 3}.items():
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] >= n
        assert con.execute("SELECT COUNT(*) FROM decisions WHERE experiment_id IS NULL").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM portfolio_snapshots").fetchone()[0] == 5
        assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert engine.active_experiment(con) is None


def test_coin_prices_survive_a_coingecko_refusal(fresh_db, monkeypatch):
    import time as _t
    from trader import crypto, marketdata
    crypto._cache.update(at=_t.time() - 300, coins={"VVV": {"current_price": 28.0, "name": "Venice Token"}})
    monkeypatch.setattr(crypto, "_refresh", lambda: (_ for _ in ()).throw(RuntimeError("HTTP Error 429")))
    assert crypto.market()["VVV"]["current_price"] == 28.0                  # last good data, 5 minutes old
    crypto._cache.update(at=_t.time() - 7200)                               # too old: fall back to Coinbase
    monkeypatch.setattr(marketdata, "http_json", lambda url, **k: {"price": "27.5", "time": "2026-09-28T14:00:00Z"}
                        if url.endswith("/ticker") else {"open": "29.0", "volume": "1000"})
    q = crypto.quote("VVV-USD", with_bars=False)
    assert q["price"] == 27.5 and round(q["change_24h_pct"], 2) == -5.17
    crypto._cache.update(at=0.0, coins={})
