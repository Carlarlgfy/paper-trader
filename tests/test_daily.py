"""Daily Trades ranking (beats cash, by EV) and Daily Analysis reports."""
import json

from trader import config, daily, db, llm


def seed(con, clock, exp_id):
    def st(ev, beats, p=0.4):
        return {"best": {"direction": "long", "move_ev_pct": ev}, "horizon_days": 5,
                "long": {"p_target": p, "p_stop": 0.3, "samples": 50, "low_confidence": False, "reward_to_risk": 1.5,
                         "move_ev_pct": ev, "kelly_pct": 8.0, "beats_cash": beats, "cash_hurdle_pct": 0.048,
                         "target": 110, "stop": 95, "instruments": {"spot": {"ev_pct_of_position": ev - 0.1}}}}
    plan = {"steps": [{"symbol": "SOL-USD", "action": "BUY", "status": "FILLED"}],
            "setups": {"SOL-USD": st(3.2, True), "BTC-USD": st(0.9, True), "DOGE-USD": st(-1.0, False)},
            "technicals": {"SOL-USD": {"label": "buy", "regime": "trending up", "bollinger_pct_b": 0.95, "rsi14": 72,
                                       "support": [100.0]}},
            "assets": {"SOL-USD": {"name": "Solana", "price": 104.0, "change_24h_pct": 5.1}, "BTC-USD": {"price": 84000},
                       "DOGE-USD": {"price": 0.2}},
            "market_context": {"fear_greed": {"value": 70, "label": "Greed"}}}
    con.execute("INSERT INTO cycles(id,started_at,status,experiment_id,plan_json,evidence_snapshot) VALUES(?,?,?,?,?,?)",
                ("c" * 32, config.now_iso(), "OK", exp_id, json.dumps(plan),
                 json.dumps({"compact": {"symbols": {"SOL-USD": {"news": [{"title": "Solana ETF inflows", "publisher": "Reuters",
                                                                          "credibility": 0.95}]}}}})))


def test_daily_trades_rank_and_advice(fresh_db, clock):
    from tests.test_ledger_rules import make_experiment
    with db.session() as con:
        exp, _ = make_experiment(con, clock, 1000)
        seed(con, clock, exp["id"])
    out = daily.trades()
    assert [t["symbol"] for t in out["trades"]] == ["SOL-USD", "BTC-USD"]        # by EV, only those beating cash
    assert [t["symbol"] for t in out["watch"]] == ["DOGE-USD"]
    sol = out["trades"][0]
    assert "pullback" in sol["entry"] and "24/7" in sol["when"] and sol["bot"]["status"] == "FILLED"


def test_daily_analysis_report_written_once(fresh_db, clock, monkeypatch):
    from tests.test_ledger_rules import make_experiment
    with db.session() as con:
        exp, _ = make_experiment(con, clock, 1000)
        seed(con, clock, exp["id"])
    seen = {}

    def fake(stage, system, data, schema, images=None):
        seen["data"] = data
        return {"verdict": "bullish", "headline": "Solana rallies", "moved": "+5.1% in 24h", "what_people_say": "Reuters: ETF inflows",
                "good": ["uptrend"], "bad": ["overbought"], "short_term": "stretched", "long_term": "constructive",
                "summary": "One. Two. Three. Four. Five."}
    monkeypatch.setattr(llm, "call", fake)
    pend = daily.pending_reports(limit=10)
    assert {s for s, _ in pend} == {"SOL-USD", "BTC-USD", "DOGE-USD"}
    sym, x = next(p for p in pend if p[0] == "SOL-USD")
    daily.write_report(sym, x)
    assert seen["data"]["news"][0]["credibility"] == 0.95
    reps = daily.reports()
    assert reps[0]["symbol"] == "SOL-USD" and reps[0]["verdict"] == "bullish" and reps[0]["change_24h_pct"] == 5.1
    assert "SOL-USD" not in {s for s, _ in daily.pending_reports(limit=10)}



def test_thin_odds_are_watched_not_traded_and_size_is_capped(fresh_db):
    from trader import daily
    st = {"best": {"direction": "long", "move_ev_pct": 19.3}, "horizon_days": 5,
          "long": {"p_target": 0.9, "p_stop": 0.05, "samples": 13, "low_confidence": True, "move_ev_pct": 19.3,
                   "kelly_pct": 100, "beats_cash": True, "cash_hurdle_pct": 0.05, "target": 1, "stop": 0.5,
                   "reward_to_risk": 1.5, "instruments": {}}}
    exp = {"account_mode": "limited_margin"}
    r = daily.trade_row("SENT-USD", st, {}, 0.02, "Sentient", exp, {"max_position_pct": 0.5}, False)
    assert r["size_pct"] == 50.0 and r["low_confidence"]
