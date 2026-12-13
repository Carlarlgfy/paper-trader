"""Top trades right now: ideas from the all-coin report, sized for the portfolio, with what's in the way."""
from fastapi.testclient import TestClient

from trader import crypto_report, top_trades, web
from tests.test_crypto_report import fake_market
from tests.test_pipeline_web import create, fakes  # noqa: F401  (fixture)


def good_setup(ev=3.0, low=False):
    side = {"p_target": 0.5, "p_stop": 0.2, "samples": 80, "low_confidence": low, "reward_pct": 9, "risk_pct": 6,
            "reward_to_risk": 1.5, "move_ev_pct": ev, "kelly_pct": 12.0, "beats_cash": True, "cash_hurdle_pct": 0.05,
            "target": 110, "stop": 94, "instruments": {}}
    return {"best": {"direction": "long", "move_ev_pct": ev}, "daily_atr_pct": 3, "horizon_days": 5, "long": side}


def test_ideas_are_sized_ranked_and_blockers_explained(fakes, clock, monkeypatch):  # noqa: F811
    fake_market(monkeypatch, clock)
    client = TestClient(web.app)
    create(client, cash=1000)
    crypto_report.refresh(with_ai=False)
    rep = crypto_report.latest()
    for c, ev in zip(rep["coins"], (4.0, 2.0, 1.0)):
        c["setup"], c["recommendation"] = good_setup(ev), {"action": "BUY", "why": []}
    rep["coins"].append({**rep["coins"][0], "symbol": "WATCHME-USD", "setup": good_setup(9.0),
                         "recommendation": {"action": "WATCH", "why": ["technicals disagree"]}})
    monkeypatch.setattr(crypto_report, "latest", lambda date=None: rep)
    d = client.get("/api/top-trades").json()
    evs = [t["ev_pct"] for t in d["trades"]]
    assert evs == sorted(evs, reverse=True) and evs[0] == 4.0             # the WATCH call (EV 9%) is left out
    t = d["trades"][0]
    assert t["action"] == "BUY" and t["can_do_now"] and 1 <= t["suggested_dollars"] <= 1000 * d["account"]["max_position_pct"] + 0.01


def test_no_cash_and_no_slot_are_reported(fakes, clock, monkeypatch):  # noqa: F811
    fake_market(monkeypatch, clock)
    client = TestClient(web.app)
    create(client, cash=0.04, holdings=[{"symbol": s, "qty": 1} for s in ("AAPL", "MSFT", "NVDA", "QQQ", "SPY")])
    crypto_report.refresh(with_ai=False)
    rep = crypto_report.latest()
    rep["coins"][0]["setup"] = good_setup()
    rep["coins"][0]["recommendation"] = {"action": "BUY", "why": []}
    monkeypatch.setattr(crypto_report, "latest", lambda date=None: rep)
    t = top_trades.now()["trades"][0]
    assert not t["can_do_now"]
    assert any("buying power" in b for b in t["blockers"]) and any("position slot" in b for b in t["blockers"])


def test_thin_history_is_left_out(fakes, clock, monkeypatch):  # noqa: F811
    fake_market(monkeypatch, clock)
    client = TestClient(web.app)
    create(client, cash=1000)
    crypto_report.refresh(with_ai=False)
    rep = crypto_report.latest()
    for c in rep["coins"]:
        c["setup"], c["recommendation"] = good_setup(low=True), None
    monkeypatch.setattr(crypto_report, "latest", lambda date=None: rep)
    assert top_trades.now()["trades"] == []
