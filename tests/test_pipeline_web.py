"""End-to-end: fake quotes + fake models -> cycle -> rules -> paper order, and the HTTP API."""
import json

import pytest
from fastapi.testclient import TestClient

from trader import config, db, engine, evidence, ledger, llm, marketdata, pipeline, reports, web
from tests.conftest import quote


@pytest.fixture
def fakes(fresh_db, clock, monkeypatch):
    prices = {"SPY": 600.0, "QQQ": 500.0, "AAPL": 300.0, "MSFT": 500.0, "NVDA": 150.0}

    def fetch(symbols):
        return {s: {**quote(s, prices.get(s, 100.0), clock), "bars": [], "prev_close": prices.get(s, 100.0)}
                for s in symbols}, {}

    monkeypatch.setattr(marketdata, "fetch_quotes", fetch)
    # These tests are about the cycle, not trade size: a $500 test account's smallest buy is ~$10.
    monkeypatch.setitem(config.rules()["bot_discipline"], "min_trade_dollars", 1)
    from trader import context, options, setups, universe
    monkeypatch.setattr(options, "volatility", lambda u: 0.3)
    monkeypatch.setattr(setups, "daily_bars", lambda s: [])
    monkeypatch.setattr(context, "market_context", lambda bases: {"stub": True})
    monkeypatch.setattr(universe, "scan", lambda *a, **k: {"crypto": [], "stock_up": [], "stock_down": [],
                                                           "errors": [], "universe": {}})
    monkeypatch.setattr(evidence, "collect", lambda syms: {
        "collected_at": config.now_iso(), "macro": {},
        "sec_filings": {}, "symbols": {s: {"symbol": s, "news": [{"source": "Test", "title": f"{s} beats estimates",
                                                                   "url": "", "published": ""}],
                                             "discussion": [], "errors": []} for s in syms}})
    calls = []
    answers = {
        "extractor": {"symbols": [{"symbol": "MSFT", "facts": ["MSFT beat estimates"], "evidence_ids": ["MSFT-N1"],
                                   "news_tone": "positive", "catalysts": ["earnings"], "concerns": []}],
                      "candidate": "MSFT", "candidate_reason": "positive earnings"},
        "strategist": {"goal_assessment": "Needs +0.3%/day; uptrends are the realistic source.",
                       "strategy": "Add to the strongest uptrend with good news.",
                       "steps": [{"symbol": "MSFT", "action": "BUY", "confidence": 0.8,
                                  "reason": "Earnings beat and uptrend.", "evidence_ids": ["MSFT-N1"]}],
                       "plain_english": "Microsoft reported good results and the price is rising.", "risk_flags": []},
        "critic": {"verdicts": [{"step": 0, "verdict": "AGREE", "reason": "Supported by MSFT-N1"}],
                   "plain_english": "Looks reasonable."},
    }

    def call(stage, system, data, schema, images=None):
        calls.append(stage)
        return answers[stage]

    monkeypatch.setattr(llm, "call", call)
    monkeypatch.setattr(llm, "unload_all", lambda: None)
    return {"answers": answers, "calls": calls, "prices": prices}


def create(client, locked=False, **kw):
    """A running portfolio. Starting holdings are normally held min_hold_hours (10 days); most tests are about
    other rules, so they start unlocked unless `locked`."""
    body = {"name": "E2E", "cash": 500, "plan": "moderate", "account_mode": "cash", "target_value": 550,
            "target_date": "2026-10-30", **kw}
    r = client.post("/api/experiments", json=body)
    assert r.status_code == 200, r.text
    if not locked:
        with db.session() as con:
            con.execute("DELETE FROM position_holds")
    return r.json()["experiment_id"]


def test_full_cycle_places_linked_paper_order(fakes):
    client = TestClient(web.app)
    create(client)
    out = pipeline.run_cycle("manual")
    assert out["status"] == "ok"
    step = out["plan"]["steps"][0]
    assert step["status"] == "FILLED" and step["verdict"] == "AGREE"
    assert fakes["calls"] == ["extractor", "strategist", "critic"]
    d = client.get(f"/api/decisions/{step['decision_id']}").json()
    assert d["order"]["decision_id"] == step["decision_id"]
    assert d["order"]["plan_version_id"] == d["plan_version_id"]
    assert [m["stage"] for m in d["model_runs"]] == ["extractor", "strategist", "critic"]
    assert d["evidence"]["symbols"]["MSFT"]["news"][0]["id"] == "MSFT-N1"
    assert any(c["name"] == "Confidence bar" and c["passed"] for c in d["rules"]["checks"])
    st = client.get("/api/status").json()
    assert st["today"]["trades_used"] == 1
    assert st["portfolio"]["positions"][0]["symbol"] == "MSFT"
    assert st["latest_plan"]["steps"][0]["status"] == "FILLED"


def test_multi_step_plan_sells_first_then_buys(fakes):
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "MSFT", "action": "BUY", "confidence": 0.8, "reason": "Uptrend", "evidence_ids": []},
        {"symbol": "AAPL", "action": "TRIM", "confidence": 0.7, "reason": "Take some profit", "evidence_ids": []}]
    fakes["answers"]["critic"]["verdicts"] = [{"step": 0, "verdict": "AGREE", "reason": "ok"},
                                              {"step": 1, "verdict": "AGREE", "reason": "ok"}]
    client = TestClient(web.app)
    create(client, cash=200, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250}])  # trim proceeds settle T+1
    out = pipeline.run_cycle("manual")
    statuses = [st["status"] for st in out["plan"]["steps"]]
    assert statuses == ["FILLED", "FILLED"]
    assert out["orders"][0]["message"].startswith("FILLED: paper SELL")   # trim executed before the buy
    st = client.get("/api/status").json()
    held = {p["symbol"]: p["qty"] for p in st["portfolio"]["positions"]}
    assert abs(held["AAPL"] - 0.5) < 1e-9 and "MSFT" in held


def test_critic_veto_turns_step_into_hold(fakes):
    fakes["answers"]["critic"] = {"verdicts": [{"step": 0, "verdict": "VETO", "reason": "Headline is not enough"}],
                                  "plain_english": "Too thin."}
    client = TestClient(web.app)
    create(client)
    out = pipeline.run_cycle("manual")
    assert out["plan"]["steps"][0]["status"] == "VETOED" and out["orders"] == [None]


def test_hold_plan_skips_critic(fakes):
    fakes["answers"]["strategist"]["steps"] = []
    client = TestClient(web.app)
    create(client)
    out = pipeline.run_cycle("manual")
    assert out["status"] == "ok" and fakes["calls"] == ["extractor", "strategist"]
    with db.session() as con:
        d = db.row(con, "SELECT * FROM decisions ORDER BY id DESC LIMIT 1")
    assert d["action"] == "HOLD" and d["approved"] == 1


def test_sell_of_unheld_symbol_is_skipped(fakes):
    fakes["answers"]["strategist"]["steps"][0]["action"] = "SELL"
    client = TestClient(web.app)
    create(client)
    out = pipeline.run_cycle("manual")
    assert out["plan"]["steps"][0]["status"] == "SKIPPED"


def test_invalid_model_output_means_no_trade(fakes):
    fakes["answers"]["strategist"] = {"steps": "YOLO"}
    client = TestClient(web.app)
    create(client)
    out = pipeline.run_cycle("manual")
    assert out["status"] == "error"
    with db.session() as con:
        assert con.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_experiment_requires_pause_and_plan_change_is_audited(fakes):
    client = TestClient(web.app)
    exp_id = create(client)
    assert client.post("/api/start").status_code == 200
    assert client.post(f"/api/experiments/{exp_id}/plan", json={"template": "aggressive"}).status_code == 409
    client.post("/api/pause")
    r = client.post(f"/api/experiments/{exp_id}/plan", json={"template": "aggressive", "max_trades_per_day": 2})
    assert r.status_code == 200
    st = client.get("/api/status").json()
    assert st["plan"]["template"] == "aggressive" and st["plan"]["params"]["max_trades_per_day"] == 2
    with db.session() as con:
        acts = [r[0] for r in con.execute("SELECT action FROM experiment_events WHERE experiment_id=?", (exp_id,))]
    assert "plan_changed" in acts and "started" in acts and "paused" in acts


def test_preview_warns_on_extreme_goal(fakes):
    client = TestClient(web.app)
    r = client.post("/api/experiments/preview", json={"cash": 500, "target_value": 1000, "target_date": "2026-10-30"})
    assert r.status_code == 200
    body = r.json()
    assert body["goal"]["difficulty"] == "extreme"
    assert len(body["all_plans"]) == 4   # conservative, moderate, aggressive, one_shot
    assert body["warnings"]


def test_daily_report_reconciles(fakes, clock):
    client = TestClient(web.app)
    clock.set(2026, 9, 24, 12, 0)  # 8:00 ET, before open
    exp_id = create(client)
    clock.set(2026, 9, 24, 14, 0)
    pipeline.run_cycle("manual")                      # BUY MSFT
    fakes["prices"]["MSFT"] = 510.0
    with db.session() as con:
        ledger.upsert_marks(con, {"MSFT": quote("MSFT", 510.0, clock)})
        exp = engine.active_experiment(con)
        plan = engine.active_plan(con, exp)
        from trader import rules
        engine.place(con, exp, plan, rules.Intent("BUY", "AMD", "model", 0.1), quote("AMD", 100, clock))  # rejected
    clock.set(2026, 9, 24, 20, 45)
    rep = reports.generate(exp_id, clock().date(), with_lesson=False)
    assert rep["reconciliation"]["ok"], rep["reconciliation"]
    assert rep["trades"]["filled"] == 1 and rep["trades"]["rejected"] == 1
    assert rep["closing_equity"] > rep["opening_equity"]


def test_paper_only_invariant():
    """No live-brokerage endpoint or order route exists anywhere in the app."""
    import pathlib
    src = "\n".join(p.read_text() for p in (pathlib.Path(config.ROOT) / "trader").rglob("*.py"))
    for forbidden in ("api.alpaca.markets", "paper-api.alpaca.markets", "robinhood.com/api", "agent.robinhood.com",
                      "/v2/orders", "api.robinhood", "robin_stocks"):
        assert forbidden not in src, forbidden


def test_new_portfolio_while_running_switches_and_restarts(fakes):
    client = TestClient(web.app)
    first = create(client)
    client.post("/api/start")
    r = client.post("/api/experiments", json={"name": "Mine", "cash": 250, "plan": "moderate", "target_value": 300,
                                              "target_date": "2026-10-30", "start": True,
                                              "holdings": [{"symbol": "AAPL", "qty": 1.5, "avg_cost": 250}]})
    assert r.status_code == 200 and r.json()["started"]
    st = client.get("/api/status").json()
    assert st["experiment"]["name"] == "Mine" and st["config"]["enabled"] is True
    assert st["portfolio"]["equity"] == 250 + 1.5 * 300
    assert any(a["id"] == first for a in st["archived"])


def test_bad_portfolio_keeps_previous_running_state(fakes):
    client = TestClient(web.app)
    create(client)
    client.post("/api/start")
    r = client.post("/api/experiments", json={"cash": -5})
    assert r.status_code == 400
    assert client.get("/api/status").json()["config"]["enabled"] is True


def test_exits_skip_the_critic_and_only_buys_are_reviewed(fakes):
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "AAPL", "action": "SELL", "confidence": 0.7, "reason": "Weak", "evidence_ids": []},
        {"symbol": "MSFT", "action": "BUY", "confidence": 0.8, "reason": "Uptrend", "evidence_ids": []}]
    fakes["answers"]["critic"] = {"verdicts": [{"step": 0, "verdict": "VETO", "reason": "should be ignored"},
                                               {"step": 1, "verdict": "VETO", "reason": "thin evidence"}],
                                  "plain_english": "No."}
    client = TestClient(web.app)
    create(client, cash=200, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250}])
    out = pipeline.run_cycle("manual")
    sell, buy = out["plan"]["steps"]
    assert sell["verdict"] == "AGREE" and sell["status"] == "FILLED"            # exits reduce risk: no critic
    assert buy["verdict"] == "VETO" and buy["status"] == "VETOED"


def test_hold_only_exits_do_not_call_the_critic(fakes):
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "AAPL", "action": "TRIM", "confidence": 0.7, "reason": "Take profit", "evidence_ids": []}]
    client = TestClient(web.app)
    create(client, cash=200, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250}])
    assert pipeline.run_cycle("manual")["plan"]["steps"][0]["status"] == "FILLED"
    assert "critic" not in fakes["calls"]


def test_daily_limit_counts_every_bot_trade(fakes):
    from trader import db
    client = TestClient(web.app)
    exp_id = create(client, cash=500, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250}])
    with db.session() as con:                    # the whole daily allowance already used
        cap = engine.active_plan(con, engine.active_experiment(con))["params"]["max_trades_per_day"]
        for i in range(cap):
            con.execute("INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,trigger,"
                        "filled_at) VALUES('x',?,?,?,0.01,100,1,'FILLED','earlier trade',?, 'model', ?)",
                        (config.now_iso(), f"Z{i}", "SELL" if i % 2 else "BUY", exp_id, config.now_iso()))
        assert ledger.filled_trades_today(con, exp_id) == cap                # sells count too
    fakes["answers"]["strategist"]["steps"] = [
        {"symbol": "AAPL", "action": "SELL", "confidence": 0.7, "reason": "Weak", "evidence_ids": []},
        {"symbol": "MSFT", "action": "BUY", "confidence": 0.8, "reason": "Uptrend", "evidence_ids": []}]
    out = pipeline.run_cycle("manual")
    assert [st["status"] for st in out["plan"]["steps"]] == ["SKIPPED", "SKIPPED"]
    assert all("limit" in st["message"] for st in out["plan"]["steps"])
    assert "critic" not in fakes["calls"]                                   # no model time on impossible steps


def test_global_daily_limit_unless_the_portfolio_sets_its_own(fakes):
    from trader import db
    client = TestClient(web.app)
    create(client)
    with db.session() as con:
        exp = engine.active_experiment(con)
        assert engine.active_plan(con, exp)["params"]["max_trades_per_day"] == config.cfg()["daily_trade_limit"] == 4
    client.post("/api/pause")
    create(client, max_trades_per_day=2)
    with db.session() as con:
        assert engine.active_plan(con, engine.active_experiment(con))["params"]["max_trades_per_day"] == 2


def test_home_page_serves_the_app(fresh_db):
    r = TestClient(web.app).get("/")
    assert r.status_code == 200 and "<html" in r.text.lower() and "/static/app.js?v=" in r.text
    assert TestClient(web.app).get("/api/state").json()["ui_version"].isdigit()


def test_pause_during_a_manual_cycle_stops_its_orders(fakes, monkeypatch):
    """Oct 12: a new portfolio's first (manual) analysis was paused mid-cycle and still bought three coins."""
    client = TestClient(web.app)
    exp_id = create(client)
    client.post("/api/start")
    real = llm.call

    def pause_mid_cycle(stage, *a, **k):
        if stage == "critic":
            client.post("/api/pause")
        return real(stage, *a, **k)
    monkeypatch.setattr(llm, "call", pause_mid_cycle)
    assert pipeline.run_cycle("manual")["status"] == "ok"
    with db.session() as con:
        assert not db.rows(con, "SELECT id FROM orders WHERE experiment_id=? AND status='FILLED'", (exp_id,))
        d = db.row(con, "SELECT risk_result FROM decisions WHERE experiment_id=? AND symbol='MSFT'", (exp_id,))
    assert d["risk_result"] == "Not placed: automation was paused during the cycle"


def test_analyze_now_while_already_paused_still_trades(fakes):
    client = TestClient(web.app)
    exp_id = create(client)
    client.post("/api/pause")
    assert pipeline.run_cycle("manual")["status"] == "ok"
    with db.session() as con:
        assert db.rows(con, "SELECT id FROM orders WHERE experiment_id=? AND status='FILLED'", (exp_id,))
