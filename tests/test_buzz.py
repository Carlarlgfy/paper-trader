"""Buzz table: coin matching, feed parsing, ranking, the full build with every source faked, history, and the API."""
import json
from datetime import timedelta

from fastapi.testclient import TestClient

from trader import buzz, config, context, crypto, web

RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Worldcoin jumps 12% as Orb rollout widens</title><link>https://n/1</link>
<description>WLD led gains.</description><pubDate>{recent}</pubDate></item>
<item><title>Bitcoin steady</title><link>https://n/2</link><description>BTC flat</description><pubDate>{recent}</pubDate></item>
<item><title>Old Worldcoin story</title><link>https://n/3</link><description></description><pubDate>{old}</pubDate></item>
</channel></rss>"""
ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>Is $ORCA the next Solana DEX play?</title><link href="https://r/1"/><content>&lt;p&gt;thoughts&lt;/p&gt;</content>
<published>{recent}</published></entry></feed>"""


def test_matcher_rules():
    m = buzz.matcher("WLD", "Worldcoin")
    assert m("Worldcoin jumps") and m("$wld up") and m("WLD rally") and not m("world news") and not m("wld lower")
    w = buzz.matcher("W", "Wormhole")
    assert not w("W is a letter") and w("$W pumps") and w("Wormhole news")
    orca = buzz.matcher("ORCA", "Orca")
    assert not orca("An orca swam by") and not orca("ORCA whales") and orca("$ORCA") and orca("Orca DEX volume")
    gram = buzz.matcher("GRAM", "Gram (prev. Toncoin)")
    assert gram("Toncoin rises") and not gram("a gram of gold")
    for t, name, noise in (("XLM", "Stellar", "a stellar game"), ("AVAX", "Avalanche", "avalanche warning"),
                           ("SENT", "Sentient", "is the AI sentient")):
        assert not buzz.matcher(t, name)(noise)
    assert buzz.matcher("XLM", "Stellar")("Stellar Lumens jumps") and buzz.matcher("AVAX", "Avalanche")("AVAX up")


def test_parse_feed_rss_and_atom(clock):
    now = clock()
    rss = buzz.parse_feed(RSS.format(recent=now.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                                     old=(now - timedelta(days=3)).strftime("%a, %d %b %Y %H:%M:%S +0000")).encode())
    assert [x["url"] for x in buzz._recent(rss, now - timedelta(hours=24))] == ["https://n/1", "https://n/2"]
    atom = buzz.parse_feed(ATOM.format(recent=now.isoformat()).encode())
    assert atom[0]["title"].startswith("Is $ORCA") and atom[0]["text"] == "thoughts"


def test_ranks_share_ties():
    r = buzz.ranks({"a": 0.0, "b": 0.0, "c": 5.0, "d": None})
    assert r == {"a": 25.0, "b": 25.0, "c": 100.0}


def fake_sources(monkeypatch, clock, oi=None):
    now = clock()
    stamp = now.strftime("%a, %d %b %Y %H:%M:%S +0000")
    oi = oi or {"WLD": 1_000_000.0, "BTC": 9e9}

    def get(url, timeout=20):
        if "reddit.com" in url:
            return ATOM.format(recent=now.isoformat()).encode()
        if "bsky.app" in url:
            posts = [{"uri": f"at://x/post/{i}", "author": {"handle": h}, "record": {"text": "$WLD to the moon"},
                      "indexedAt": now.isoformat()} for i, h in enumerate(["a", "a", "b"])] if "WLD" in url else []
            return json.dumps({"posts": posts}).encode()
        if "open-interest" in url:
            return json.dumps({"data": [{"instId": f"{k}-USDT-SWAP", "oiUsd": str(v)} for k, v in oi.items()]}).encode()
        if "funding-rate" in url:
            return json.dumps({"data": [{"instId": "WLD-USDT-SWAP", "fundingRate": "0.0001"}]}).encode()
        return RSS.format(recent=stamp, old=stamp).encode()
    monkeypatch.setattr(buzz, "_get", get)
    monkeypatch.setattr(buzz.time, "sleep", lambda s: None)
    monkeypatch.setattr(buzz, "coins", lambda: ["BTC", "WLD", "ORCA", "SOL"])
    monkeypatch.setattr(context, "trending", lambda: ["SOL", "WLD"])
    monkeypatch.setattr(crypto, "market", lambda force=False: {
        "BTC": {"name": "Bitcoin", "current_price": 100000, "total_volume": 3e10, "market_cap": 2e12},
        "WLD": {"name": "Worldcoin", "current_price": 0.5, "total_volume": 3e8, "market_cap": 1e9},
        "ORCA": {"name": "Orca", "current_price": 1.8, "total_volume": 1e7, "market_cap": 1e8},
        "SOL": {"name": "Solana", "current_price": 150, "total_volume": 5e9, "market_cap": 8e10}})


def test_build_scores_every_coin_and_logs(fresh_db, clock, monkeypatch):
    fake_sources(monkeypatch, clock)
    r = buzz.build()
    by = {c["symbol"]: c for c in r["coins"]}
    w = by["WLD-USD"]
    assert w["bluesky"] == 2 and w["bluesky_posts"] == 3            # one account posting twice counts once
    assert w["news"] == 5 * 2                                        # one fresh WLD headline in each of 5 feeds (the 3-day-old one dropped)
    assert by["ORCA-USD"]["reddit"] == 1 and w["trending_rank"] == 2
    assert w["funding_8h_pct"] == 0.01 and w["volume_vs_7d"] is None and w["oi_change_24h_pct"] is None
    assert set(w["parts"]) == {"chatter", "news", "searches"}       # volume and futures wait for history
    assert r["coins"][0]["symbol"] == "WLD-USD" and buzz.latest()["id"]


def test_history_fills_volume_futures_and_change(fresh_db, clock, monkeypatch):
    start = clock()
    fake_sources(monkeypatch, clock)
    for k in range(13):                                              # a day of reports, every 2 hours
        clock.value = start + timedelta(hours=2 * k)
        buzz.build()
    fake_sources(monkeypatch, clock, oi={"WLD": 1_500_000.0, "BTC": 9e9})
    clock.value = start + timedelta(hours=26)
    w = {c["symbol"]: c for c in buzz.build()["coins"]}["WLD-USD"]
    assert w["volume_vs_7d"] == 1.0 and w["oi_change_24h_pct"] == 50.0
    assert set(w["parts"]) == set(buzz.PARTS) and w["buzz_change"] is not None


def test_due_and_api(fresh_db, clock, monkeypatch):
    assert buzz.due(120)
    fake_sources(monkeypatch, clock)
    buzz.build()
    assert not buzz.due(120)
    clock.value += timedelta(minutes=121)
    assert buzz.due(120)
    d = TestClient(web.app).get("/api/buzz").json()
    assert d["report"]["coins"] and d["every_minutes"] == config.cfg().get("buzz_minutes", 120)


READ = {"what_people_say": "Excited about the rally.", "catalyst": "Coinbase listing (item 1)", "hype_signs": "moon talk",
        "red_flags": "none", "sentiment": "bullish", "chatter_quality": "organic", "already_priced_in": "partly",
        "technicals_agree": "yes", "stage": "building", "call": "consider_buy", "confidence": 0.7,
        "reasoning": "Attention is rising with the trend."}


def test_already_ran_flags_pumps():
    assert buzz.already_ran({"change_24h_pct": 3, "change_7d_pct": 45}) == "up +45% in 7 days"
    assert buzz.already_ran({"rsi_daily": 80}) == "daily RSI 80 (overbought)"
    assert buzz.already_ran({"change_24h_pct": 5, "roc_20d_pct": 10, "rsi_daily": 55}) is None


def test_read_coin_wont_let_a_pump_stay_a_buy(fresh_db, monkeypatch):
    seen = {}

    def fake_call(stage, system, data, schema, images=None):
        seen.update(stage=stage, data=data)
        return dict(READ, already_priced_in="yes")
    monkeypatch.setattr(buzz.llm, "call", fake_call)
    coin = {"symbol": "BAT-USD", "name": "Basic Attention", "buzz": 80, "texts": [{"source": "Reddit", "text": "BAT pumping", "url": "u"}]}
    tech = {"price": {"change_24h_pct": 25.0, "change_7d_pct": 30}, "technicals": {"label": "buy"},
            "odds": {"ev_pct": 3.0, "beats_cash": True}}
    r = buzz.read_coin(coin, tech)
    assert seen["stage"] == "buzz_reader" and seen["data"]["items"] == ["1. [Reddit] BAT pumping"]
    assert seen["data"]["code_flags"]["already_ran"] == "up +25% in 24 hours"
    assert r["call"] == "avoid_chasing" and "priced in" in r["code_note"]
    monkeypatch.setattr(buzz.llm, "call", lambda *a, **k: dict(READ))          # not priced in, odds beat cash
    assert buzz.read_coin(coin, tech)["call"] == "consider_buy"                 # the model may still argue for it
    tech["odds"]["beats_cash"] = False
    assert buzz.read_coin(coin, tech)["call"] == "avoid_chasing"                # ...but not with odds below cash
    monkeypatch.setattr(buzz.llm, "call", lambda *a, **k: dict(READ, chatter_quality="mostly_promo_or_bots",
                                                              catalyst="none found"))
    r = buzz.read_coin(coin, {"price": {}, "odds": {"beats_cash": True}})
    assert r["call"] == "watch" and "promo or bots" in r["code_note"] and "no real catalyst" in r["code_note"]


def test_read_pending_reads_between_cycles_and_feeds_the_cycle(fresh_db, clock, monkeypatch):
    fake_sources(monkeypatch, clock)
    monkeypatch.setattr(buzz, "_held_coins", lambda: ["ORCA-USD"])
    rep = buzz.build()
    assert rep["to_read"][0] == "ORCA-USD" and set(rep["to_read"]) == {"ORCA-USD", "WLD-USD", "SOL-USD", "BTC-USD"}  # holding first
    monkeypatch.setattr(buzz, "technicals", lambda: {})
    monkeypatch.setattr(buzz.llm, "call", lambda *a, **k: dict(READ))
    assert buzz.read_pending(3, busy=lambda: True) == 0                         # a trading cycle is running: wait
    assert buzz.read_pending(1) == 1 and list(buzz.latest()["reads"]) == ["ORCA-USD"]
    buzz.read_pending(2)
    done = list(buzz.latest()["reads"])
    assert len(done) == 3 and done[0] == "ORCA-USD"                             # 1 + 2 of 4 read so far
    reads = buzz.reads_for(done[1:2])
    assert list(reads) == done[1:2] and reads[done[1]]["call"] == "consider_buy"
    assert set(buzz.picks()) <= set(done) and len(buzz.picks(2)) == 2
    from trader import memory
    assert "Buzz read" in json.dumps(memory.recall([done[1]]))
    clock.value += timedelta(hours=7)
    assert buzz.reads_for() == {}                                               # stale reads aren't used


def test_shortlist_gives_buzz_picks_a_seat(monkeypatch):
    from trader import universe
    monkeypatch.setattr(universe, "scan", lambda *a, **k: {"crypto": [], "stock_up": [], "stock_down": [],
                                                          "errors": [], "universe": {}})
    picked, info = universe.shortlist("crypto", False, False, ["ORCA-USD"], [], extra={"WLD-USD": "Buzz read: early"})
    assert picked == ["ORCA-USD", "WLD-USD"] and info["why"]["WLD-USD"] == "Buzz read: early"
