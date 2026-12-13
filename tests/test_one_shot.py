"""One-shot plan: measured odds of reaching the goal, one all-in pick, then hold with no stop-loss."""
import math

from fastapi.testclient import TestClient

from trader import db, engine, ledger, llm, marketdata, one_shot, pipeline, web
from tests.test_pipeline_web import fakes  # noqa: F401  (fixture)


def test_odds_are_capped_by_a_fair_bet_and_grow_with_volatility():
    calm, wild = one_shot.p_touch(0.01, 2.0, 80), one_shot.p_touch(0.08, 2.0, 80)
    assert 0 <= calm < wild < 0.5          # a fair bet can't touch 2x more than half the time
    assert one_shot.p_touch(0.05, 1.0, 10) == 1.0
    assert one_shot.p_touch(0.05, 2.0, 0) == 0.0


def test_odds_from_bars_include_the_past_hit_rate():
    bars = [{"c": 100 * math.exp(0.05 * math.sin(i)), "h": 100 * math.exp(0.05 * math.sin(i)) * 1.01}
            for i in range(300)]
    o = one_shot.odds(bars, 2.0, 80)
    assert o["past_windows"] == 220 and o["past_hit_rate"] == 0.0 and 0 <= o["p_model"] < 0.5
    assert one_shot.odds(bars[:30], 2.0, 80) is None   # too little history to measure


def test_broken_histories_are_rejected():
    good = [{"c": 1.0 + 0.01 * (i % 3), "h": 1.05} for i in range(200)]
    spliced = [{"c": 0.003, "h": 0.003}] * 100 + [{"c": 1.4, "h": 1.5}] * 100   # GRAM-USD, Oct 12
    zeros = good[:150] + [{"c": 0.0, "h": 0.0}] * 3                             # MNT-USD, Oct 12
    assert one_shot.clean(good)[0]
    assert one_shot.clean(spliced) == (None, "price changed 467x in one day (broken or spliced data)")
    assert one_shot.clean(zeros)[0] is None and one_shot.odds(spliced, 2.0, 80) is None


def _setup(monkeypatch, fakes):  # noqa: F811
    ranked = [{"symbol": s, "why_scanned": "test", "days_left": 80, "p_model": p, "daily_vol_pct": 5.0,
               "history_days": 300, "past_hit_rate": 0.1, "past_windows": 220}
              for s, p in (("DOGE-USD", 0.31), ("SOL-USD", 0.22), ("BTC-USD", 0.08))]
    monkeypatch.setattr(one_shot, "rank", lambda *a: (ranked, {"universe": {"crypto": 3}, "errors": [], "scored": 3}))
    fakes["prices"]["DOGE-USD"] = 0.25
    fakes["answers"]["strategist"] = {"symbol": "DOGE-USD", "confidence": 0.4, "reason": "Best measured odds.",
                                      "bull_case": "High volatility.", "main_risk": "Can halve."}
    fakes["answers"]["critic"] = {"verdict": "AGREE", "reason": "No red flags."}
    client = TestClient(web.app)
    r = client.post("/api/experiments", json={"name": "1x", "cash": 400, "plan": "one_shot", "account_mode": "cash",
                                              "target_value": 800, "target_date": "2026-12-31"})
    assert r.status_code == 200, r.text
    return r.json()["experiment_id"]


def _crypto_quotes(fakes, clock):  # noqa: F811
    from tests.conftest import quote

    def fetch(symbols):
        return {s: {**quote(s, fakes["prices"].get(s, 100.0), clock, kind="CRYPTOCURRENCY"), "bars": []}
                for s in symbols}, {}
    return fetch


def test_one_shot_buys_once_with_everything_then_holds(fakes, monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(marketdata, "fetch_quotes", _crypto_quotes(fakes, clock))
    exp_id = _setup(monkeypatch, fakes)
    out = pipeline.run_cycle("manual")
    assert out["status"] == "ok", out
    with db.session() as con:
        orders = db.rows(con, "SELECT symbol, side, status, notional FROM orders WHERE experiment_id=?", (exp_id,))
        pf = ledger.portfolio(con, exp_id)
    assert [(o["symbol"], o["side"], o["status"]) for o in orders] == [("DOGE-USD", "BUY", "FILLED")]
    assert orders[0]["notional"] > 390 and pf["cash"] < 10
    assert fakes["calls"] == ["strategist", "critic"]

    # A crash doesn't trigger a stop-loss, and the next cycle doesn't buy anything else.
    fakes["prices"]["DOGE-USD"] = 0.05
    with db.session() as con:
        exp = engine.active_experiment(con)
        assert engine.run_protective_exits(con, exp, engine.active_plan(con, exp),
                                           {"DOGE-USD": _crypto_quotes(fakes, clock)(["DOGE-USD"])[0]["DOGE-USD"]}) == []
    pipeline.run_cycle("manual")
    with db.session() as con:
        assert db.row(con, "SELECT COUNT(*) n FROM orders WHERE experiment_id=?", (exp_id,))["n"] == 1
    assert fakes["calls"] == ["strategist", "critic"]

    # Once the account is worth the target, it sells.
    fakes["prices"]["DOGE-USD"] = 0.55
    pipeline.run_cycle("manual")
    with db.session() as con:
        last = db.row(con, "SELECT side, status FROM orders WHERE experiment_id=? ORDER BY id DESC LIMIT 1", (exp_id,))
    assert (last["side"], last["status"]) == ("SELL", "FILLED")


def test_critic_veto_means_no_trade_yet(fakes, monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(marketdata, "fetch_quotes", _crypto_quotes(fakes, clock))
    exp_id = _setup(monkeypatch, fakes)
    fakes["answers"]["critic"] = {"verdict": "VETO", "reason": "Exchange hack reported."}
    assert pipeline.run_cycle("manual")["status"] == "ok"
    with db.session() as con:
        assert not db.rows(con, "SELECT id FROM orders WHERE experiment_id=?", (exp_id,))


def test_pause_during_a_one_shot_cycle_means_no_buy(fakes, monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(marketdata, "fetch_quotes", _crypto_quotes(fakes, clock))
    exp_id = _setup(monkeypatch, fakes)
    client = TestClient(web.app)
    client.post("/api/start")
    real = llm.call

    def pause_mid_cycle(stage, *a, **k):
        if stage == "critic":
            client.post("/api/pause")
        return real(stage, *a, **k)
    monkeypatch.setattr(llm, "call", pause_mid_cycle)
    assert pipeline.run_cycle("manual")["status"] == "ok"
    with db.session() as con:
        assert not db.rows(con, "SELECT id FROM orders WHERE experiment_id=?", (exp_id,))
