"""Daily harvest boil-down (synthetic raw files) and the daily deep read (model faked)."""
import gzip
import json

from trader import buzz, config, deep, harvest

DAY = "2026-09-23"


def write(folder, name, rows, part="000001", cut=False):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.{part}.jsonl.gz"
    data = "".join(json.dumps(r) + "\n" for r in rows).encode()
    blob = gzip.compress(data)
    path.write_bytes(blob[:-12] if cut else blob)   # cut=True: a run killed before closing its file


def raw_day(root):
    f = root / "raw" / DAY
    base = 1790121600  # 2026-09-23 00:00 UTC
    write(f, "trades", [[base + 60 * i, "WLD-USD", "buy" if i % 4 else "sell", 0.5 + i * 0.001, 1000] for i in range(100)]
          + [[base + 7000, "WLD-USD", "buy", 0.6, 50_000]])
    write(f, "trades", [[base + 9000, "WLD-USD", "sell", 0.6, 100]], part="000002", cut=True)
    write(f, "books", [{"t": base + 60 * i, "p": "WLD-USD", "mid": 0.55, "spread_bps": 4.0, "bid_1": 30000,
                        "ask_1": 10000, "imbalance_1": 0.5} for i in range(3)])
    write(f, "futures", [{"t": base, "b": "WLD", "oi_usd": 1e6, "funding_8h_pct": 0.01},
                         {"t": base + 80000, "b": "WLD", "oi_usd": 1.2e6, "funding_8h_pct": 0.02}])
    write(f, "bluesky", [{"t": base + 3600 * (i % 24), "a": f"did:{i % 5}", "x": f"$WLD looking strong today, post number {i}",
                          "c": ["WLD"]} for i in range(30)])
    write(f, "reddit", [{"t": base, "k": "comments", "x": "Worldcoin orb rollout is real news here", "u": "r1", "c": ["WLD"]}])
    write(f, "news", [{"t": base, "s": "CoinDesk", "x": "Worldcoin expands Orb program", "u": "n1", "c": ["WLD"]}])
    (f / "stats.json").write_text(json.dumps({"stored_bytes": 999, "sources": {"bluesky": {"bytes_in": 4_000_000_000}}}))
    return f


def test_process_boils_down_and_deletes(fresh_db, data_dir):
    folder = raw_day(data_dir)
    s = harvest.process(DAY)
    assert not folder.exists() and s["bytes_in"] == 4_000_000_000 and s["coins"] == 1
    d = deep.board(DAY)
    assert d["coins"] == 1 and d["pending"] == 1 and d["harvest"]["day"] == DAY
    with __import__("trader").db.session() as con:
        x = json.loads(con.execute("SELECT data_json FROM daily_coin_data WHERE symbol='WLD-USD'").fetchone()[0])
    m = x["market"]
    assert m["trades"] == 101 and m["whale_trades"] == 1 and m["whale_net_buy_usd"] == 30_000   # the cut-off file's row was lost, the rest kept
    assert 0.7 < m["taker_buy_share"] < 0.9 and x["liquidity"]["imbalance_1pct"] == 0.5
    assert x["futures"]["oi_change_pct"] == 20.0
    c = x["chatter"]
    assert c["bluesky_posts"] == 30 and c["bluesky_accounts"] == 5 and c["top5_accounts_share"] == 1.0 and c["reddit_comments"] == 1
    assert len(x["texts"]["bluesky"]) == 5        # one per account
    assert x["texts"]["news"][0]["s"] == "CoinDesk"


def test_sink_writes_parts_and_stats(data_dir):
    sink = harvest.Sink()
    sink.seen("bluesky", 500)
    sink.write("bluesky", {"x": 1})
    sink.flush()
    sink.close()
    day = harvest.utc_day()
    st = json.loads((data_dir / "raw" / day / "stats.json").read_text())
    assert st["sources"]["bluesky"] == {"bytes_in": 500, "messages": 1, "kept": 1}
    assert list(harvest._read(data_dir / "raw" / day, "bluesky")) == [{"x": 1}]
    again = harvest.Sink()                       # after a restart the day's counts carry on
    again.seen("bluesky", 100)
    assert again.stats[day]["bluesky"]["bytes_in"] == 600


def test_book_metrics():
    m = harvest.book_metrics({99.0: 10, 98.5: 10, 90.0: 100}, {101.0: 5, 103.0: 50})
    assert m["mid"] == 100 and m["spread_bps"] == 200 and m["bid_1"] == 990 and m["bid_2"] == 990 + 985 and m["ask_1"] == 505
    assert harvest.book_metrics({}, {1: 1}) is None


def test_deep_read_every_coin_and_feed(fresh_db, data_dir, monkeypatch):
    raw_day(data_dir)
    harvest.process(DAY)
    seen = {}

    def fake(stage, system, data, schema, images=None):
        seen.update(stage=stage, data=data)
        return {"what_people_say": "x", "catalyst": "Orb expansion (N1)", "hype_signs": "none", "red_flags": "none",
                "sentiment": "bullish", "chatter_quality": "organic", "already_priced_in": "no", "technicals_agree": "yes",
                "stage": "early", "call": "consider_buy", "confidence": 0.6, "reasoning": "r",
                "order_flow": "buyers aggressive, a whale bought", "outlook": "o"}
    monkeypatch.setattr(deep.llm, "call", fake)
    monkeypatch.setattr(buzz, "technicals", lambda: {"WLD-USD": {"price": {"change_24h_pct": 2}, "odds": {"beats_cash": True}}})
    assert deep.read_pending(1, busy=lambda: True) == 0
    assert deep.read_pending(5) == 1 and deep.read_pending(5) == 0
    assert seen["stage"] == "deep_reader" and seen["data"]["headlines"][0].startswith("N1. [CoinDesk]")
    assert "texts" not in seen["data"]["that_day"] and seen["data"]["that_day"]["market"]["trades"] == 101
    r = deep.reads_for()
    assert r["WLD-USD"]["call"] == "consider_buy" and r["WLD-USD"]["day"] == DAY
    assert buzz.picks() == {"WLD-USD": "Deep read: early attention, catalyst: Orb expansion (N1)"}
    assert deep.board()["reads"][0]["symbol"] == "WLD-USD"


def test_deep_read_holds_hype_to_the_rules(fresh_db, data_dir, monkeypatch):
    raw_day(data_dir)
    harvest.process(DAY)
    monkeypatch.setattr(deep.llm, "call", lambda *a, **k: {
        "what_people_say": "x", "catalyst": "none found", "hype_signs": "bots", "red_flags": "none", "sentiment": "bullish",
        "chatter_quality": "mostly_promo_or_bots", "already_priced_in": "yes", "technicals_agree": "yes", "stage": "late",
        "call": "consider_buy", "confidence": 0.9, "reasoning": "r", "order_flow": "f", "outlook": "o"})
    r = deep.read_coin(DAY, "WLD-USD", {"price": {"change_7d_pct": 60}, "odds": {"beats_cash": True}})
    assert r["call"] == "avoid_chasing" and r["already_ran"] == "up +60% in 7 days"
