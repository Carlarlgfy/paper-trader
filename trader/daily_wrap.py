"""Daily wrap: the last 24 hours in crypto, once a day. The best (and worst) of the day plus the news stories that
most likely moved the market, each summarized in a sentence.

"Most likely moved the market" is measured, not guessed:
  1. Collect the day's headlines from crypto newsrooms (CoinDesk, The Block, Decrypt, Cointelegraph) and Google News
     searches for crypto and macro (Fed, inflation, stocks).
  2. Merge the same story from different outlets (coverage = how many outlets ran it).
  3. Tag which coins each story is about (or Bitcoin for market-wide stories) and measure the EXTRA move it came with:
     the 2 hours after it minus the 2 hours before (so a story during a steady all-day slide gets no credit for the
     slide), compared with that coin's normal 2-hour move.
  4. Impact score = source credibility x coverage x size of the extra move; price recaps ("Bitcoin trades near
     $85,000") are marked down because they describe moves rather than cause them.
The small model then picks up to 5 of the top-ranked stories (by id, so it can't invent one) and writes one sentence
each on why it mattered. It's a correlation in time, not proof of cause, and the write-up says "likely".
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from . import config, crypto, crypto_report, db, evidence, llm, market_calendar, memory, timing

_building = threading.Lock()

FEEDS = [
    ("https://www.coindesk.com/arc/outboundfeeds/rss/", "CoinDesk", "crypto"),
    ("https://www.theblock.co/rss.xml", "The Block", "crypto"),
    ("https://decrypt.co/feed", "Decrypt", "crypto"),
    ("https://cointelegraph.com/rss", "Cointelegraph", "crypto"),
    ("https://news.google.com/rss/search?q=bitcoin+OR+crypto+OR+ethereum+when:1d&hl=en-US&gl=US&ceid=US:en",
     "Google News", "crypto"),
    ("https://news.google.com/rss/search?q=%22federal+reserve%22+OR+inflation+OR+%22stock+market%22+OR+tariffs"
     "+when:1d&hl=en-US&gl=US&ceid=US:en", "Google News", "macro"),
]
# Words that mark a story as market-wide (its reaction is measured on Bitcoin).
MARKET_WORDS = ("fed", "federal reserve", "rate cut", "rate hike", "inflation", "cpi", "jobs report", "tariff",
                "sec", "etf", "regulation", "stablecoin", "treasury", "recession", "liquidation", "hack", "exploit",
                "crypto market", "sell-off", "selloff", "rally")
# Headlines that describe the price instead of moving it (recaps, previews, predictions).
RECAP = re.compile(r"commentary|opinion|column|breakingviews|price (of|today|prediction|analysis|update)|trades? (near|at|around)|things to watch|market news for|"
                   r"what happened|markets? (wrap|today)|morning brief|daily (recap|brief)|live updates?|here'?s why|"
                   r"(is|are) (up|down) today|price:|price news", re.I)
# Macro stories matter to crypto through U.S. rates, inflation data, the dollar and risk appetite. Direct drivers
# count fully; a story that only mentions inflation (a retailer's prices, a foreign central bank) counts less.
MACRO_STRONG = re.compile(r"\b(fed|federal reserve|powell|fomc|cpi|pce|payrolls?|jobs report|unemployment|treasur(y|ies)|"
                          r"yields?|dollar|tariffs?|recession|wall street|s&p|nasdaq|rate (cut|hike)s?)\b", re.I)
MACRO_WEAK = re.compile(r"\b(inflation|interest rates?|economy|gdp|consumer)\b", re.I)
REACTION_HOURS = 2
MAX_STORIES_TO_MODEL = 12


def _when(s: str) -> datetime | None:
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=config.ET)


def _words(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9$]+", evidence._norm(title)) if len(w) > 2}


def collect(now: datetime, hours: int = 24) -> tuple[list[dict], list[str]]:
    """Headlines from the last `hours`, merged across outlets, with credibility and coverage."""
    since = now - timedelta(hours=hours)
    raw, errors = [], []
    for url, source, kind in FEEDS:
        try:
            for it in evidence.fetch_rss(url, source, 100):
                ts = _when(it["published"])
                if ts and since <= ts <= now + timedelta(minutes=5):
                    score, tier, publisher = evidence.credibility(source, it["title"], it["url"])
                    raw.append({**it, "ts": ts, "kind": kind, "credibility": score, "tier": tier, "publisher": publisher})
        except Exception as exc:
            errors.append(f"{source} ({kind}): {str(exc)[:80]}")
    raw.sort(key=lambda x: -x["credibility"])       # the most credible outlet's version leads each merged story
    stories: list[dict] = []
    for it in raw:
        w = _words(it["title"])
        for st in stories:  # same story if the headlines share most of their words
            if w and len(w & st["_w"]) / max(1, min(len(w), len(st["_w"]))) >= 0.6:
                st["outlets"].add(it["publisher"])
                st["coverage"] = len(st["outlets"])      # distinct outlets, not repeats of one feed
                st["ts"] = min(st["ts"], it["ts"])
                break
        else:
            stories.append({**it, "_w": w, "coverage": 1, "outlets": {it["publisher"]}})
    return stories, errors


def tag_coins(stories: list[dict], coins: dict) -> None:
    """Which Robinhood coins each story is about; market-wide stories are measured on Bitcoin."""
    # Full names match in any case ("solana"); tickers only in capitals ("NEAR", not "near $84,000"; "TRUMP" the
    # coin is named "Official Trump", so "Trump administration" doesn't count).
    names = {(row.get("name") or "").lower(): base for base, row in coins.items() if len(row.get("name") or "") >= 4}
    tickers = {base: base for base in coins if len(base) >= 3}
    for st in stories:
        text = " " + re.sub(r"[^a-z0-9 ]", " ", st["title"].lower()) + " "
        raw = " " + re.sub(r"[^A-Za-z0-9 ]", " ", st["title"]) + " "
        hit = [b for n, b in names.items() if f" {n} " in text] + [b for t, b in tickers.items() if f" {t} " in raw]
        st["coins"] = sorted(set(hit), key=hit.index)
        st["market_wide"] = st["kind"] == "macro" or any(w in text for w in (f" {m} " for m in MARKET_WORDS))


def _typical_move(bars: list[dict], steps: int) -> float:
    c = [float(b["c"]) for b in bars if b.get("c")]
    moves = sorted(abs(c[i] / c[i - steps] - 1) for i in range(steps, len(c)) if c[i - steps] > 0)
    return moves[len(moves) // 2] if moves else 0.0


def reactions(stories: list[dict], bars_for) -> None:
    """Price change in the REACTION_HOURS after each story, relative to that coin's usual move over that time."""
    steps = REACTION_HOURS * 4                          # 15-minute bars
    for st in stories:
        sym = (st["coins"][0] if st["coins"] else "BTC") + "-USD"
        bars = bars_for(sym)
        if not bars:
            continue
        times = [datetime.fromisoformat(b["t"]) for b in bars]
        i = next((k for k, t in enumerate(times) if t >= st["ts"]), None)
        if i is None or i == 0:
            continue
        j = min(len(bars) - 1, i + steps)
        k = max(0, i - 1 - (j - i + 1))                     # same length window before the story
        at, after, earlier = float(bars[i - 1]["c"]), float(bars[j]["c"]), float(bars[k]["c"])
        typical = _typical_move(bars, steps) or 0.005
        move, drift = after / at - 1, at / earlier - 1
        extra = move - drift                                  # change in direction/speed after the story
        st["reaction"] = {"symbol": sym, "pct": round(move * 100, 2), "before_pct": round(drift * 100, 2),
                          "extra_pct": round(extra * 100, 2), "hours": round((j - i + 1) / 4, 1),
                          "vs_normal": round(abs(extra) / typical, 1)}


def rank(stories: list[dict]) -> list[dict]:
    for st in stories:
        size = min(4.0, (st.get("reaction") or {}).get("vs_normal", 0.5))
        st["recap"] = bool(RECAP.search(st["title"]))
        st["relevance"] = relevance(st)
        st["impact"] = round(st["credibility"] * (1 + math.log2(st["coverage"])) * (0.5 + size) * st["relevance"]
                             * (1.2 if st["market_wide"] else 1.0) * (0.3 if st["recap"] else 1.0), 3)
    return sorted((s for s in stories if s["relevance"] > 0), key=lambda s: -s["impact"])


def relevance(st: dict) -> float:
    """1 for crypto stories and direct U.S. macro drivers, 0.4 for inflation-in-passing, 0 for unrelated macro."""
    if st.get("kind") != "macro" or st.get("coins"):
        return 1.0
    return 1.0 if MACRO_STRONG.search(st["title"]) else 0.4 if MACRO_WEAK.search(st["title"]) else 0.0


def refresh(with_ai: bool = True) -> dict | None:
    """Build a wrap unless one is already being built."""
    if not _building.acquire(blocking=False):
        return None
    try:
        return build(with_ai)
    finally:
        _building.release()


def building() -> bool:
    return _building.locked()


def build(with_ai: bool = True) -> dict:
    started = time.time()
    now = config.now_utc()
    last = crypto_report.latest()
    fresh = last and (now - datetime.fromisoformat(last["created_at"])).total_seconds() < 1800
    report = last if fresh else (crypto_report.refresh(with_ai=False) or crypto_report.latest())
    coins = crypto.market()
    stories, errors = collect(now)
    tag_coins(stories, coins)
    cache: dict[str, list] = {}

    def bars_for(sym):
        if sym not in cache:
            try:
                cache[sym] = crypto.quote(sym)["bars"] if len(cache) < 15 else []
            except Exception:
                cache[sym] = []
        return cache[sym]
    reactions(stories, bars_for)
    ranked = rank(stories)[:MAX_STORIES_TO_MODEL]
    for i, st in enumerate(ranked):
        st["id"] = f"S{i + 1}"
    lead = report["leaders"]
    wrap = {"market_date": market_calendar.market_date(now).isoformat(), "created_at": config.now_iso(),
            "window": {"from": (now - timedelta(hours=24)).isoformat(), "to": now.isoformat()},
            "report_id": report.get("id"), "overview": report["overview"],
            "gainers": lead["gainers_24h"][:5], "losers": lead["losers_24h"][:5],
            "best_longs": lead["best_longs"][:3], "best_shorts": lead["best_shorts"][:3],
            "tradable_shorts": lead["tradable_shorts"][:2], "buy_setups": lead["buy_setups"][:5],
            "stories": [_public(st) for st in ranked], "headlines_read": len(stories), "news_errors": errors}
    if with_ai and ranked:
        try:
            _narrate(wrap)
        except Exception as exc:
            wrap["ai_error"] = str(exc)[:300]
    wrap["build_seconds"] = round(time.time() - started, 1)
    timing.record("daily_wrap", wrap["build_seconds"], {"rebuilt_report": not fresh, "with_ai": bool(wrap.get("ai"))})
    with db.session() as con:
        cur = con.execute("INSERT INTO daily_wraps(market_date, created_at, wrap_json) VALUES(?,?,?)",
                          (wrap["market_date"], wrap["created_at"], json.dumps(wrap, default=str)))
        wrap["id"] = cur.lastrowid
        top = next((s for s in wrap["stories"] if s.get("picked")), wrap["stories"][0] if wrap["stories"] else None)
        memory.write(con, "macro", "market", "daily_wrap",
                     (f"{wrap['ai']['verdict']}: {wrap['ai']['headline']}; " if wrap.get("ai") else "")
                     + (f"top story: {top['title'][:120]}" if top else "no major stories"))
    return wrap


def _public(st: dict) -> dict:
    return {"id": st.get("id"), "title": st["title"], "url": st["url"], "publisher": st["publisher"],
            "tier": st["tier"], "credibility": st["credibility"], "published": st["ts"].isoformat(),
            "coverage": st["coverage"], "outlets": sorted(st["outlets"])[:6], "coins": st["coins"][:4],
            "market_wide": st["market_wide"], "kind": st["kind"], "recap": st.get("recap", False),
            "reaction": st.get("reaction"), "impact": st["impact"]}


def _narrate(wrap: dict) -> None:
    def et(ts):
        return datetime.fromisoformat(ts).astimezone(config.ET).strftime("%a %-I:%M %p ET")
    o = wrap["overview"]
    data = {
        "market": {k: o.get(k) for k in ("coins", "up", "down", "median_24h_pct", "btc_24h_pct", "btc_following",
                                          "daily_uptrend_share")} | {"fear_greed": (o.get("fear_greed") or {}).get("value")},
        "top_gainers": [(x["symbol"], x["change_24h_pct"]) for x in wrap["gainers"]],
        "top_losers": [(x["symbol"], x["change_24h_pct"]) for x in wrap["losers"]],
        "best_hindsight_buy": [(x["symbol"], x["move"]["net_pct"]) for x in wrap["best_longs"]],
        "best_hindsight_short_possible_on_robinhood": [(x["symbol"], x["move"]["net_pct"]) for x in wrap["tradable_shorts"]],
        "stories": [{"id": s["id"], "headline": s["title"][:150], "outlet": s["publisher"], "credibility": s["credibility"],
                     "outlets_covering": s["coverage"], "published": et(s["published"]), "type": s["kind"],
                     "about": s["coins"] or ["whole market"],
                     "price_reaction": (f"{s['reaction']['symbol']} {s['reaction']['pct']:+.2f}% in the next "
                                        f"{s['reaction']['hours']}h after {s['reaction']['before_pct']:+.2f}% in the "
                                        f"{s['reaction']['hours']}h before; extra move {s['reaction']['extra_pct']:+.2f}% "
                                        f"= {s['reaction']['vs_normal']}x a normal move")
                     if s.get("reaction") else "not measurable"} for s in wrap["stories"]],
        "earlier_today": memory.recall([], budget_chars=600).get("macro", []),
    }
    ids = [s["id"] for s in wrap["stories"]]
    out = llm.DailyWrap.model_validate(llm.call("wrap_writer", llm.DAILY_WRAP_PROMPT, data, llm.daily_wrap_schema(ids)))
    picked = {p.id: p.why_it_mattered for p in out.top_stories}
    for s in wrap["stories"]:
        if s["id"] in picked:
            s["picked"], s["why_it_mattered"] = True, picked[s["id"]]
    wrap["ai"] = {**out.model_dump(exclude={"top_stories"}), "top_story_ids": [p.id for p in out.top_stories],
                  "written_at": config.now_iso()}


def latest(date: str | None = None) -> dict | None:
    with db.session() as con:
        r = (db.row(con, "SELECT id, wrap_json FROM daily_wraps WHERE market_date=? ORDER BY id DESC LIMIT 1", (date,))
             if date else db.row(con, "SELECT id, wrap_json FROM daily_wraps ORDER BY id DESC LIMIT 1"))
    return {**json.loads(r["wrap_json"]), "id": r["id"]} if r else None


def dates(limit: int = 30) -> list[str]:
    with db.session() as con:
        return [r[0] for r in con.execute("SELECT DISTINCT market_date FROM daily_wraps ORDER BY market_date DESC LIMIT ?",
                                          (limit,))]


def due(hour_et: int) -> bool:
    """Once a day, at hour_et Eastern (crypto never closes, so the 'day' is the 24 hours up to then). A wrap written
    by hand earlier that day doesn't count: the evening one still comes."""
    now = config.now_utc().astimezone(config.ET)
    slot = now.replace(hour=hour_et, minute=0, second=0, microsecond=0)
    if now < slot:
        return False
    last = latest()
    return not last or datetime.fromisoformat(last["created_at"]) < slot


def estimate() -> dict:
    last = crypto_report.latest()
    fresh = bool(last and (config.now_utc() - datetime.fromisoformat(last["created_at"])).total_seconds() < 1800)
    return timing.estimate("daily_wrap", {"rebuilt_report": not fresh, "with_ai": True}, match=("rebuilt_report", "with_ai"))
