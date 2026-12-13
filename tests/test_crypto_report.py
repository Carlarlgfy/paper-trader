"""All-coin Crypto Report: hindsight moves, Bitcoin link, recommendations, storage, API and the scan hook."""
import math
from datetime import timedelta

from fastapi.testclient import TestClient

from trader import config, context, crypto, crypto_report, llm, memory, setups, universe, web
from tests.test_pipeline_web import fakes  # noqa: F401  (fixture)


def bars_15m(now, n=300, base=100.0, amp=0.05, drift=0.0):
    out = []
    for i in range(n):
        t = now - timedelta(minutes=15 * (n - i))
        p = base * (1 + amp * math.sin(i / 12) + drift * i)
        out.append({"t": t.isoformat(), "o": p, "h": p * 1.002, "l": p * 0.998, "c": p, "v": 1000 + i})
    return out


def daily(now, n=200, base=100.0, step=0.004, mult=1.0):
    out, p = [], base
    for i in range(n):
        p *= 1 + mult * (step + 0.02 * math.sin(i * 1.7))
        out.append({"t": (now - timedelta(days=n - i)).isoformat(), "o": p, "h": p * 1.03, "l": p * 0.97, "c": p, "v": 1e6})
    return out


def test_hindsight_finds_best_long_and_short(clock):
    now = clock()
    b = [{"t": (now - timedelta(minutes=15 * (10 - i))).isoformat(), "o": c, "h": c, "l": c, "c": c, "v": 1}
         for i, c in enumerate([100, 110, 90, 95, 120, 100, 80, 85, 90, 88])]
    h = crypto_report.hindsight(b, now, 24, cost=0.003)
    assert h["long"]["entry"] == 90 and h["long"]["exit"] == 120 and h["long"]["gross_pct"] == 33.33
    assert h["long"]["net_pct"] == round((120 / 90 - 1 - 0.006) * 100, 2)
    assert h["short"]["entry"] == 120 and h["short"]["exit"] == 80 and h["short"]["gross_pct"] == 33.33
    assert h["hold_pct"] == -12.0


def test_btc_link_measures_how_much_a_coin_follows_bitcoin(clock):
    now = clock()
    btc, alt = daily(now), daily(now, mult=2.0)
    link = crypto_report.btc_link(alt, btc)
    assert link["corr"] > 0.95 and 1.8 < link["beta"] < 2.2


def test_recommendation_follows_the_bots_rules():
    good = {"p_target": 0.6, "reward_pct": 9.0, "risk_pct": 6.0, "move_ev_pct": 2.0, "kelly_pct": 12.0,
            "beats_cash": True, "low_confidence": False}
    c = {"symbol": "SOL-USD", "setup": {"long": good, "short": good}, "technicals": {"composite_score": 40, "label": "buy"},
         "vs_btc_24h_pct": 1.0}
    assert crypto_report.recommend(c) == {"action": "BUY", "strength": "strong", "why": crypto_report.recommend(c)["why"]}
    c["technicals"]["composite_score"] = -10            # technicals fight the long; a coin can't be shorted
    assert crypto_report.recommend(c)["action"] == "WATCH"
    c["symbol"] = "BTC-USD"                              # Bitcoin can be shorted through /MBT
    assert crypto_report.recommend(c)["action"] == "SHORT"
    c["setup"]["long"] = {**good, "low_confidence": True}
    c["symbol"], c["technicals"]["composite_score"] = "DOGE-USD", 50
    assert crypto_report.recommend(c)["action"] == "WATCH"


def fake_market(monkeypatch, clock):
    now = clock()
    rows = {b: {"name": b.title(), "current_price": 100.0, "total_volume": 5e8, "market_cap": 1e10 * (i + 1),
                "price_change_percentage_1h_in_currency": 0.5 * i, "price_change_percentage_24h_in_currency": 3.0 * i - 2,
                "price_change_percentage_7d_in_currency": 5.0 * i} for i, b in enumerate(["BTC", "ETH", "SOL", "USDC"])}
    monkeypatch.setattr(crypto, "market", lambda force=False: rows)
    monkeypatch.setattr(crypto, "quote", lambda s: {"symbol": s, "price": 100.0, "instrument_type": "CRYPTOCURRENCY",
                                                    "bars": bars_15m(now, amp=0.03 * (1 + len(s) % 3))})
    monkeypatch.setattr(setups, "daily_bars", lambda s: daily(now, mult=1.0 + 0.3 * len(s) % 2))
    monkeypatch.setattr(context, "fear_greed", lambda: {"value": 60, "label": "Greed"})
    config.rules()["crypto"]["stablecoins_excluded_from_scan"]  # USDC must be skipped
    return rows


def test_build_narrate_store_and_serve(fresh_db, clock, monkeypatch):
    fake_market(monkeypatch, clock)
    seen = {}

    def fake_call(stage, system, data, schema, images=None):
        seen[stage] = data
        return {"verdict": "neutral", "headline": "Mixed day", "market_summary": "m", "best_performers": "b",
                "missed_moves": "x", "what_to_watch": "w", "lesson": "l"}
    monkeypatch.setattr(llm, "call", fake_call)
    rep = crypto_report.refresh()
    syms = {c["symbol"] for c in rep["coins"]}
    assert syms == {"BTC-USD", "ETH-USD", "SOL-USD"}                     # stablecoin skipped
    assert rep["overview"]["coins"] == 3 and rep["ai"]["headline"] == "Mixed day"
    btc = next(c for c in rep["coins"] if c["symbol"] == "BTC-USD")
    assert btc["hindsight"]["short"]["robinhood_way"].startswith("short 1 /MBT")
    sol = next(c for c in rep["coins"] if c["symbol"] == "SOL-USD")
    assert sol["hindsight"]["short"]["robinhood_way"] is None and sol["hindsight"]["long"]["robinhood_way"] == "buy the coin"
    assert all(c["recommendation"]["action"] in ("BUY", "SHORT", "SELL", "WATCH") for c in rep["coins"])
    assert len(llm._dump(seen["crypto_reporter"])) < 12000                 # the model gets a compressed summary
    body = TestClient(web.app).get("/api/crypto-report").json()
    assert body["report"]["id"] == rep["id"] and body["building"] is False
    assert any(n["kind"] == "crypto_report" for n in memory.today()["class"]["crypto"])
    assert not crypto_report.due(120)
    clock.value += timedelta(minutes=121)
    assert crypto_report.due(120)


def test_scan_puts_coins_with_buy_setups_first(fresh_db, clock, monkeypatch):
    fake_market(monkeypatch, clock)
    monkeypatch.setattr(crypto_report, "recommendations", lambda max_age_hours=3.0: {
        "BTC-USD": {"action": "BUY", "ev_pct": 1.5}, "SOL-USD": {"action": "WATCH", "ev_pct": 0.2}})
    out = universe.scan("crypto_only")
    assert out["crypto"][0]["symbol"] == "BTC-USD" and "Crypto Report: BUY setup" in out["crypto"][0]["why"]


def test_prediction_odds_skip_politics_and_partial_word_matches(monkeypatch):
    from trader import predictions
    m = lambda title: {"title": title, "choice": "", "yes_bid": 0.4, "yes_ask": 0.42, "volume_24h": 1000, "close_time": ""}
    monkeypatch.setattr(predictions, "markets", lambda cat, n: [
        m("Will the Fed cut rates in October?"), m("Will Ohio's governor be from the Democratic party?"),
        m("Will the party guest window open?"), m("Bitcoin above $150k this year?")])
    qs = [o["question"] for o in context.prediction_odds(["RAY", "BTC"])]
    assert qs == ["Will the Fed cut rates in October?", "Bitcoin above $150k this year?"]


def test_second_cycle_does_not_duplicate_a_waiting_order(fakes, clock):  # noqa: F811
    from trader import pipeline
    from tests.test_pipeline_web import create
    clock.set(2026, 9, 24, 23, 0)          # 7pm ET: stock market closed, so a stock sell is queued for the open
    fakes["answers"]["strategist"]["steps"] = [{"symbol": "AAPL", "action": "TRIM", "confidence": 0.8,
                                                "reason": "Take profit", "evidence_ids": []}]
    client = TestClient(web.app)
    create(client, cash=200, holdings=[{"symbol": "AAPL", "qty": 1, "avg_cost": 250}])
    first = pipeline.run_cycle("manual")["plan"]["steps"][0]
    second = pipeline.run_cycle("manual")["plan"]["steps"][0]
    assert first["status"] == "QUEUED" and second["status"] == "SKIPPED" and "already waiting" in second["message"]



def test_recommendation_uses_the_technicals_score_scale():
    lg = {"p_target": 0.3, "reward_pct": 9.0, "risk_pct": 6.0, "move_ev_pct": 2.0, "kelly_pct": 5.0,
          "beats_cash": True, "low_confidence": False}
    c = {"symbol": "SOL-USD", "setup": {"long": lg}, "vs_btc_24h_pct": 1.0}
    assert crypto_report.recommend({**c, "technicals": {"composite_score": 25}})["strength"] == "moderate"
    assert crypto_report.recommend({**c, "technicals": {"composite_score": 35}})["strength"] == "strong"
    weak = {**c, "setup": {"long": {**lg, "move_ev_pct": -1.0, "beats_cash": False}}}
    assert crypto_report.recommend({**weak, "technicals": {"composite_score": -5}})["action"] == "WATCH"   # mildly soft
    assert crypto_report.recommend({**weak, "technicals": {"composite_score": -25}})["action"] == "SELL"
