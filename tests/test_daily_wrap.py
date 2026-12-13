"""Daily wrap: news merged across outlets, tagged to coins, ranked by measured price reaction."""
from datetime import timedelta

from fastapi.testclient import TestClient

from trader import daily_wrap, evidence, llm, memory, timing, web
from tests.test_crypto_report import fake_market


def rss_time(dt):
    return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")


def fake_feeds(monkeypatch, now):
    h = lambda n: rss_time(now - timedelta(hours=n))
    items = {
        "CoinDesk": [{"title": "SEC approves spot Solana ETF", "url": "u1", "published": h(10)},
                     {"title": "Old story from two days ago", "url": "u0", "published": h(48)}],
        "The Block": [{"title": "SEC approves spot Solana ETF in landmark decision", "url": "u2", "published": h(9)}],
        "Decrypt": [{"title": "Trump administration weighs stablecoin plan", "url": "u3", "published": h(5)},
                    {"title": "Bitcoin trades near $84,000 as NEAR jumps", "url": "u4", "published": h(3)}],
    }
    monkeypatch.setattr(evidence, "fetch_rss", lambda url, source, limit=4: [
        {**it, "source": source} for it in items.get(source, [])])


def test_collect_merges_outlets_and_keeps_the_window(fresh_db, clock, monkeypatch):
    fake_feeds(monkeypatch, clock())
    stories, errors = daily_wrap.collect(clock())
    titles = [s["title"] for s in stories]
    assert "Old story from two days ago" not in titles and not errors
    sol = next(s for s in stories if "Solana" in s["title"])
    assert sol["coverage"] == 2 and sol["outlets"] == {"CoinDesk", "The Block"}


def test_coin_tagging_avoids_common_word_false_matches(clock):
    coins = {"SOL": {"name": "Solana"}, "NEAR": {"name": "NEAR Protocol"}, "TRUMP": {"name": "Official Trump"},
             "BTC": {"name": "Bitcoin"}}
    st = [{"title": t, "kind": "crypto"} for t in ("SEC approves spot Solana ETF", "Trump administration weighs plan",
                                                    "Bitcoin trades near $84,000 as NEAR jumps")]
    daily_wrap.tag_coins(st, coins)
    assert st[0]["coins"] == ["SOL"] and st[0]["market_wide"]           # "sec"/"etf" = market-wide too
    assert st[1]["coins"] == []                                          # not the TRUMP coin
    assert st[2]["coins"] == ["BTC", "NEAR"]                             # capital NEAR only, not "near $84,000"


def test_reaction_is_measured_against_a_normal_move(clock):
    now = clock()
    bars = []
    for i in range(200):
        p = 100.0 * (1 + 0.001 * (i % 2))                                # calm: ~0.1% wiggles
        if i >= 150:
            p = 110.0                                                    # jump right after the story
        bars.append({"t": (now - timedelta(minutes=15 * (200 - i))).isoformat(), "c": p})
    st = [{"coins": ["SOL"], "ts": now - timedelta(minutes=15 * 50)}]
    daily_wrap.reactions(st, lambda s: bars)
    assert st[0]["reaction"]["symbol"] == "SOL-USD" and 9.8 < st[0]["reaction"]["pct"] <= 10.0
    assert st[0]["reaction"]["vs_normal"] > 10                         # far bigger than a normal 2 hours


def test_build_ranks_picks_by_id_and_stores(fresh_db, clock, monkeypatch):
    fake_market(monkeypatch, clock)
    fake_feeds(monkeypatch, clock())
    seen = {}

    def fake_call(stage, system, data, schema, images=None):
        seen[stage] = (data, schema)
        if stage == "wrap_writer":
            return {"verdict": "bullish", "headline": "ETF day", "summary": "s",
                    "top_stories": [{"id": "S1", "why_it_mattered": "The ETF approval likely lifted SOL."}],
                    "best_of_day": "b", "lesson": "l"}
        return {"verdict": "neutral", "headline": "h", "market_summary": "m", "best_performers": "b",
                "missed_moves": "x", "what_to_watch": "w", "lesson": "l"}
    monkeypatch.setattr(llm, "call", fake_call)
    w = daily_wrap.refresh()
    ids = seen["wrap_writer"][1]["properties"]["top_stories"]["items"]["properties"]["id"]["enum"]
    assert ids == [s["id"] for s in w["stories"]]                        # the model can only pick real stories
    assert w["stories"][0]["title"].startswith("SEC approves spot Solana ETF")   # credible + 2 outlets ranks first
    assert w["stories"][0]["picked"] and w["ai"]["top_story_ids"] == ["S1"]
    body = TestClient(web.app).get("/api/daily-wrap").json()
    assert body["wrap"]["id"] == w["id"] and body["dates"] == [w["market_date"]]
    assert timing.history("daily_wrap")[0]["ok"]
    assert any(n["kind"] == "daily_wrap" for n in memory.today()["macro"]["market"])


def test_due_once_a_day_after_the_hour(fresh_db, clock, monkeypatch):
    clock.set(2026, 9, 24, 23, 0)                                        # 7 PM ET
    assert not daily_wrap.due(20)
    clock.set(2026, 9, 25, 0, 30)                                        # 8:30 PM ET
    assert daily_wrap.due(20)
    fake_market(monkeypatch, clock)
    fake_feeds(monkeypatch, clock())
    monkeypatch.setattr(llm, "call", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("model offline")))
    w = daily_wrap.refresh()
    assert "ai_error" in w and not daily_wrap.due(20)                     # numbers still saved; not rebuilt again today


def test_a_steady_slide_gives_no_credit_and_recaps_rank_low(clock):
    now = clock()
    bars = [{"t": (now - timedelta(minutes=15 * (200 - i))).isoformat(), "c": 100.0 * (0.999 ** i)} for i in range(200)]
    st = [{"coins": ["BTC"], "ts": now - timedelta(minutes=15 * 50)}]
    daily_wrap.reactions(st, lambda s: bars)
    assert st[0]["reaction"]["pct"] < -0.5 and abs(st[0]["reaction"]["extra_pct"]) < 0.1   # falling, but no faster
    stories = [{"title": t, "credibility": 0.85, "coverage": 1, "market_wide": True, "reaction": {"vs_normal": 2}}
               for t in ("Bitcoin trades near $85,000 ahead of expiry", "Fed signals more rate hikes")]
    assert [s["title"] for s in daily_wrap.rank(stories)][0] == "Fed signals more rate hikes"



def test_macro_relevance_prefers_direct_us_drivers():
    mk = lambda t: {"title": t, "kind": "macro", "coins": []}
    assert daily_wrap.relevance(mk("Fed's Barr says more rate hikes are needed")) == 1.0
    assert daily_wrap.relevance(mk("Dollar at two-month high as hot PMI fuels fears")) == 1.0
    assert daily_wrap.relevance(mk("Aldi cuts grocery prices amid inflation")) == 0.4
    assert daily_wrap.relevance(mk("Hungarian bond bulls bet on euro path")) == 0.0
    assert daily_wrap.relevance({"title": "NYSE taps Blockchain.com", "kind": "crypto", "coins": []}) == 1.0



def test_a_wrap_written_by_hand_in_the_morning_doesnt_skip_the_evening_one(fresh_db, clock, monkeypatch):
    fake_market(monkeypatch, clock)
    fake_feeds(monkeypatch, clock())
    monkeypatch.setattr(llm, "call", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    clock.set(2026, 9, 24, 7, 30)                                         # 3:30 AM ET, by hand
    daily_wrap.refresh()
    clock.set(2026, 9, 25, 0, 5)                                          # 8:05 PM ET the same day
    assert daily_wrap.due(20)
