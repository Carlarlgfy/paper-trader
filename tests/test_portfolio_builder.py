"""Portfolio builder: stocks + bonds (bond ETFs) + crypto + cash."""
import pytest
from fastapi.testclient import TestClient

from trader import assets, db, engine, ledger, rules, web
from tests.conftest import quote
from tests.test_pipeline_web import fakes  # noqa: F401  (fixture)


def cq(sym, price, clock):
    return {**quote(sym, price, clock, kind="CRYPTOCURRENCY", exch="CCC"), "symbol": sym}


def test_asset_classes():
    assert assets.asset_class("BND", "ETF") == "bonds"
    assert assets.asset_class("SPY", "ETF") == "stocks"
    assert assets.asset_class("BTC-USD", "CRYPTOCURRENCY") == "crypto"
    assert assets.normalize("btc", "crypto") == "BTC-USD"
    assert assets.normalize("aapl", "stocks") == "AAPL"


def test_builder_with_dollar_amounts(fakes, monkeypatch):
    from trader import marketdata
    base = marketdata.fetch_quotes

    def fetch(symbols):
        q, e = base(symbols)
        for s in symbols:
            if s.endswith("-USD"):
                q[s]["instrument_type"], q[s]["exchange"], q[s]["price"] = "CRYPTOCURRENCY", "CCC", 80000.0
            if s == "BND":
                q[s]["price"] = 70.0
        return q, e

    monkeypatch.setattr(marketdata, "fetch_quotes", fetch)
    client = TestClient(web.app)
    body = {"name": "Mix", "cash": 100, "plan": "moderate", "target_value": 1100, "target_date": "2026-10-30",
            "holdings": [{"asset": "stocks", "symbol": "aapl", "amount": 300},
                         {"asset": "bonds", "symbol": "BND", "qty": 2, "avg_cost": 65},
                         {"asset": "crypto", "symbol": "btc", "amount": 400}]}
    pv = client.post("/api/experiments/preview", json=body).json()
    assert pv["starting_equity"] == pytest.approx(100 + 300 + 140 + 400)
    alloc = {k: round(v["pct"], 4) for k, v in pv["allocation"].items() if k in ("stocks", "bonds", "crypto", "cash")}
    assert alloc == {"stocks": round(300 / 940, 4), "bonds": round(140 / 940, 4),
                     "crypto": round(400 / 940, 4), "cash": round(100 / 940, 4)}
    btc = next(h for h in pv["holdings"] if h["symbol"] == "BTC-USD")
    assert btc["qty"] == pytest.approx(0.005) and btc["avg_cost"] == 80000.0
    assert client.post("/api/experiments", json={**body, "start": True}).status_code == 200
    st = client.get("/api/status").json()
    assert {p["symbol"]: p["asset_class"] for p in st["portfolio"]["positions"]} == \
        {"AAPL": "stocks", "BND": "bonds", "BTC-USD": "crypto"}


def test_builder_rejects_empty_holding(fakes):
    client = TestClient(web.app)
    r = client.post("/api/experiments/preview", json={"cash": 10, "holdings": [{"asset": "stocks", "symbol": "AAPL"}]})
    assert r.status_code == 400 and "dollars or in shares" in r.json()["detail"]


def test_crypto_trades_when_stock_market_closed_and_settles_instantly(fresh_db, clock):
    from tests.test_ledger_rules import make_experiment
    clock.set(2026, 9, 26, 16, 0)  # Saturday
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 500, plan="aggressive", target_date="2026-10-30")
        buy = engine.place(con, exp, plan, rules.Intent("BUY", "BTC-USD", "manual"), cq("BTC-USD", 80000, clock))
        assert buy["status"] == "FILLED" and buy["cost_bps"] == 30.0
        stock = engine.place(con, exp, plan, rules.Intent("BUY", "AAPL", "manual"), quote("AAPL", 300, clock))
        assert stock["status"] == "QUEUED"
        sell = engine.place(con, exp, plan, rules.Intent("SELL", "BTC-USD", "manual"), cq("BTC-USD", 81000, clock))
        assert sell["status"] == "FILLED"
        cash = ledger.cash_state(con, exp["id"])
    assert cash["unsettled"] == 0 and cash["settled"] == cash["cash"]


def test_cheap_crypto_allowed_but_cheap_stock_not(fresh_db, clock):
    from tests.test_ledger_rules import make_experiment
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 500, plan="aggressive")
        doge = engine.place(con, exp, plan, rules.Intent("BUY", "DOGE-USD", "manual"), cq("DOGE-USD", 0.2, clock))
        penny = engine.place(con, exp, plan, rules.Intent("BUY", "PNNY", "manual"), quote("PNNY", 0.5, clock))
    assert doge["status"] == "FILLED" and penny["status"] == "REJECTED"


def test_leveraged_etf_counts_at_its_multiple(fresh_db, clock):
    from tests.test_ledger_rules import make_experiment
    with db.session() as con:
        exp, plan = make_experiment(con, clock, 1000, plan="aggressive")
        o = engine.place(con, exp, plan, rules.Intent("BUY", "TQQQ", "manual"), quote("TQQQ", 80, clock, kind="ETF"))
        cons, cplan = make_experiment(con, clock, 1000, plan="conservative")
        blocked = engine.place(con, cons, cplan, rules.Intent("BUY", "SQQQ", "manual"), quote("SQQQ", 20, clock, kind="ETF"))
    assert o["status"] == "FILLED" and o["notional"] == pytest.approx(1000 * 0.40 / 3, abs=0.01)
    assert blocked["status"] == "REJECTED" and "Leveraged" in blocked["message"]




def test_goal_can_change_while_running_and_is_logged(fakes):  # noqa: F811
    from tests.test_pipeline_web import create
    client = TestClient(web.app)
    exp_id = create(client)
    prev = client.post(f"/api/experiments/{exp_id}/goal", json={"target_value": 550, "target_date": "2026-10-04",
                                                               "preview": True}).json()
    assert prev["goal"]["required_daily_return"] > 0
    assert client.get("/api/status").json()["experiment"]["target_date"] == "2026-10-30"   # preview saves nothing
    r = client.post(f"/api/experiments/{exp_id}/goal", json={"target_value": 550, "target_date": "2026-10-04"})
    assert r.status_code == 200
    e = client.get("/api/status").json()["experiment"]
    assert e["target_value"] == 550 and e["target_date"] == "2026-10-04"
    with db.session() as con:
        assert con.execute("SELECT action FROM experiment_events WHERE experiment_id=? ORDER BY id DESC", (exp_id,)).fetchone()[0] == "goal_changed"
    assert client.post(f"/api/experiments/{exp_id}/goal", json={"target_value": 550, "target_date": "2026-09-01"}).status_code == 400
