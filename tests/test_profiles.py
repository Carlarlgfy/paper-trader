"""Saved portfolios: pick one, run it, stop it; Auto strategy follows the goal."""
from fastapi.testclient import TestClient

import time

from trader import config, pipeline, plans, web
from tests.test_pipeline_web import fakes  # noqa: F401  (fixture)

BODY = {"name": "Balanced", "cash": 400, "account_mode": "cash", "plan": "auto", "target_value": 1000,
        "target_date": "2026-10-30", "max_trades_per_day": 3,
        "holdings": [{"asset": "stocks", "symbol": "MSFT", "amount": 200}, {"asset": "bonds", "symbol": "BND", "qty": 1}]}


def test_save_list_run_stop(fakes):
    client = TestClient(web.app)
    pid = client.post("/api/profiles", json=BODY).json()["id"]
    listed = client.get("/api/profiles").json()
    assert listed[0]["name"] == "Balanced" and listed[0]["summary"]["holdings"] == ["MSFT", "BND"]
    assert client.get("/api/status").json()["experiment"] is None      # nothing runs until picked
    r = client.post(f"/api/profiles/{pid}/run")
    assert r.status_code == 200
    st = client.get("/api/status").json()
    assert st["experiment"]["notes"] == f"profile:{pid}" and st["config"]["enabled"] is True
    assert st["plan"]["template"] == "auto" and st["plan"]["risk_level"] >= 0.8  # $700 -> $1,000 by Oct 30: steep
    for _ in range(100):                     # Start also begins an analysis; Stop is refused until it finishes
        if not pipeline.busy():
            break
        time.sleep(0.05)
    assert client.post("/api/stop").status_code == 200
    st = client.get("/api/status").json()
    assert st["experiment"] is None and st["config"]["enabled"] is False
    assert client.get("/api/profiles").json()[0]["last_experiment_id"] is not None


def test_edit_and_delete(fakes):
    client = TestClient(web.app)
    pid = client.post("/api/profiles", json=BODY).json()["id"]
    client.post("/api/profiles", json={**BODY, "id": pid, "name": "Renamed", "cash": 50})
    p = client.get("/api/profiles").json()[0]
    assert p["name"] == "Renamed" and p["payload"]["cash"] == 50
    client.delete(f"/api/profiles/{pid}")
    assert client.get("/api/profiles").json() == []


def test_invalid_profile_rejected(fakes):
    client = TestClient(web.app)
    assert client.post("/api/profiles", json={**BODY, "cash": -1}).status_code == 400


def test_auto_strategy_thresholds():
    assert plans.recommend({"target_value": 1, "required_daily_return": 0.0005, "difficulty": "reasonable"})[0] == "conservative"
    assert plans.recommend({"target_value": 1, "required_daily_return": 0.002, "difficulty": "aggressive"})[0] == "moderate"
    assert plans.recommend({"target_value": 1, "required_daily_return": 0.02, "difficulty": "extreme"})[0] == "aggressive"
    assert plans.recommend(None)[0] == "moderate"


def test_risk_dial_rises_with_less_time_and_after_setbacks():
    from datetime import datetime, timezone
    from trader import goals
    now = datetime(2026, 9, 24, 14, 0, tzinfo=timezone.utc)
    lots_of_time = goals.metrics(1000, 1000, 1100, "2027-06-30", now.isoformat(), [], now)
    little_time = goals.metrics(1000, 1000, 1100, "2026-10-02", now.isoformat(), [], now)
    after_loss = goals.metrics(1000, 900, 1100, "2026-10-30", now.isoformat(), [], now)
    before_loss = goals.metrics(1000, 1000, 1100, "2026-10-30", now.isoformat(), [], now)
    reached = goals.metrics(1000, 1150, 1100, "2026-10-30", now.isoformat(), [], now)
    l = {k: plans.risk_level(g)[0] for k, g in [("long", lots_of_time), ("short", little_time), ("loss", after_loss),
                                                 ("before", before_loss), ("reached", reached)]}
    assert l["long"] < l["before"] < l["short"] and l["before"] < l["loss"] and l["reached"] == 0.1
    calm, _, _ = plans.adaptive_params(lots_of_time)
    bold, _, _ = plans.adaptive_params(little_time)
    assert calm["max_position_pct"] < bold["max_position_pct"] and calm["min_confidence"] > bold["min_confidence"]
    assert calm["options_max_premium_pct"] == 0 and bold["options_max_premium_pct"] > 0
