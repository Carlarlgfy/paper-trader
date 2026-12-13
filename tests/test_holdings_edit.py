"""Pause -> edit holdings -> continue: changes are transfers, not trades."""
from datetime import timedelta

from fastapi.testclient import TestClient

from trader import benchmarks, db, ledger, marketdata, pipeline, web
from tests.conftest import quote
from tests.test_pipeline_web import create, fakes  # noqa: F401  (fixture)


def setup(client):
    exp_id = create(client, cash=100, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250},
                                                {"symbol": "MSFT", "qty": 1, "avg_cost": 400}])
    client.post("/api/pause")
    return exp_id


def test_edit_is_refused_while_running(fakes):  # noqa: F811
    client = TestClient(web.app)
    exp_id = setup(client)
    client.post("/api/start")
    r = client.post(f"/api/experiments/{exp_id}/holdings", json={"cash": 100, "holdings": []})
    assert r.status_code == 409


def test_edit_moves_holdings_cash_start_value_and_goal_without_counting_as_trading(fakes, clock):  # noqa: F811
    client = TestClient(web.app)
    exp_id = setup(client)
    clock.value += timedelta(minutes=5)
    before = client.get("/api/status").json()
    start, target = before["experiment"]["starting_equity"], before["experiment"]["target_value"]
    body = {"cash": 150, "holdings": [{"symbol": "AAPL", "asset": "stocks", "qty": 2},     # +1 AAPL (+$300)
                                      {"symbol": "NVDA", "asset": "stocks", "amount": 300}]}  # MSFT removed (-$500), NVDA +$300
    prev = client.post(f"/api/experiments/{exp_id}/holdings", json={**body, "preview": True}).json()
    assert prev["net_transfer"] == 300 - 500 + 300 + 50
    assert client.get("/api/status").json()["experiment"]["starting_equity"] == start      # preview changes nothing
    r = client.post(f"/api/experiments/{exp_id}/holdings", json=body)
    assert r.status_code == 200, r.text
    st = client.get("/api/status").json()
    held = {p["symbol"]: p["qty"] for p in st["portfolio"]["positions"]}
    assert held == {"AAPL": 2, "NVDA": 2} and st["portfolio"]["cash"] == 150
    assert st["experiment"]["starting_equity"] == start + 150
    assert abs(st["experiment"]["target_value"] - target * (start + 150) / start) < 0.01    # same % goal
    with db.session() as con:
        assert ledger.flows(con, exp_id) == 150
        assert ledger.day_open_equity(con, exp_id) == st["portfolio"]["equity"]           # not a gain for the bot
        assert con.execute("SELECT COUNT(*) FROM orders WHERE experiment_id=? AND status='FILLED'", (exp_id,)).fetchone()[0] == 0
        assert benchmarks.load(con, exp_id)["sma_rule"]["start_equity"] == start + 150
    assert pipeline.state()["last_cycle_started_at"] is None                                 # Start re-analyzes now


def test_removing_a_holding_cancels_its_waiting_orders(fakes, clock):  # noqa: F811
    client = TestClient(web.app)
    exp_id = setup(client)
    with db.session() as con:
        con.execute("INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id) "
                    "VALUES('c',?, 'MSFT','SELL',1,400,400,'QUEUED','queued sell',?)", (clock().isoformat(), exp_id))
    r = client.post(f"/api/experiments/{exp_id}/holdings", json={"cash": 100, "holdings": [{"symbol": "AAPL", "qty": 1}]}).json()
    assert len(r["canceled_orders"]) == 1
    with db.session() as con:
        assert con.execute("SELECT status FROM orders WHERE id=?", (r["canceled_orders"][0],)).fetchone()[0] == "CANCELLED"


def test_cant_remove_unsettled_cash(fakes):  # noqa: F811
    client = TestClient(web.app)
    exp_id = setup(client)
    with db.session() as con:
        con.execute("INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,note) VALUES(?,?,?,?,?,?)",
                    (exp_id, "2026-09-24T14:00:00+00:00", "sell", 500, "2026-09-25", "sale"))
    r = client.post(f"/api/experiments/{exp_id}/holdings", json={"cash": 0, "holdings": [
        {"symbol": "AAPL", "qty": 1}, {"symbol": "MSFT", "qty": 1}]})
    assert r.status_code == 400 and "settled" in r.json()["detail"]


def test_switching_to_instant_account_frees_unsettled_sale_money(fakes, clock):  # noqa: F811
    client = TestClient(web.app)
    exp_id = setup(client)
    with db.session() as con:          # a stock sale today: settles tomorrow
        con.execute("INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,note) VALUES(?,?,?,?,?,?)",
                    (exp_id, clock().isoformat(), "sell", 500, "2026-09-25", "sale"))
    bp = client.get("/api/status").json()["portfolio"]["buying_power"]["crypto"]
    assert bp == 100                                                      # cash account: only settled cash
    r = client.post(f"/api/experiments/{exp_id}/account", json={"account_mode": "limited_margin"})
    assert r.status_code == 200 and "Instant" in r.json()["label"]
    st = client.get("/api/status").json()
    assert st["portfolio"]["buying_power"]["crypto"] == 600 and st["experiment"]["account_mode"] == "limited_margin"
    assert client.post(f"/api/experiments/{exp_id}/account", json={"account_mode": "bogus"}).status_code == 400
