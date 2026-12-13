"""Buzz: how much attention every Robinhood coin is getting, without reading X (Twitter).

X closed free access, so instead of reading Crypto Twitter directly, this measures what CT excitement leaves behind:
  - chatter:   posts naming the coin in the last 24 hours on Reddit's crypto boards, plus the number of different
               Bluesky accounts posting about it (so one spam bot counts once),
  - news:      headlines naming it on CoinDesk, Cointelegraph, Decrypt, The Block and Watcher.Guru (which relays
               breaking X news),
  - searches:  its place on CoinGecko's trending list (what people are searching for right now),
  - volume:    24-hour trading volume versus its own average over the past week of Buzz reports,
  - leverage:  futures open interest change over 24 hours (OKX), plus the funding rate.
Each part is ranked against all the other coins (0 = least of all, 100 = most), and the Buzz score is the average
of the parts available. Everything is logged every buzz_minutes, so scripts/buzz_check.py can later test whether
rising buzz actually comes before price moves.

Then the local model READS the chatter (`read_pending`): for each coin worth a look (holdings, the most-talked-about,
the fastest-rising), every post and headline goes to the model together with the coin's technicals and measured odds
from the Crypto Report. It works through what people say, the real catalyst, hype signs, red flags, whether the move
is already priced in and whether the technicals agree, and ends with a call: consider_buy, watch, avoid_chasing or
avoid. Code then holds the model to its own rules: consider_buy needs organic or news-driven chatter, a real
catalyst, an early or building stage and technicals that aren't against it (otherwise watch), and a coin that already
ran (big 24h/7d/20d gain or overbought) can't stay consider_buy when the read says it's priced in or its odds don't
beat cash (avoid_chasing). The trading cycle shows each shortlisted coin's
read to the strategist and the critic, and coins read as consider_buy get a seat on the shortlist.

No account or API key is needed for any source.
"""
from __future__ import annotations

import email.utils
import html
import json
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from . import config, context, crypto, crypto_report, db, llm, memory, timing

REDDIT = ("CryptoCurrency", "CryptoMarkets", "altcoin", "CryptoMoonShots", "SatoshiStreetBets")
NEWS = {"CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/", "Cointelegraph": "https://cointelegraph.com/rss",
        "Decrypt": "https://decrypt.co/feed", "The Block": "https://www.theblock.co/rss.xml",
        "Watcher.Guru": "https://watcher.guru/news/feed"}
BLUESKY = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"
OKX_OI = "https://www.okx.com/api/v5/public/open-interest?instType=SWAP"
OKX_FUNDING = "https://www.okx.com/api/v5/public/funding-rate?instId=ANY"
UA = {"User-Agent": "Mozilla/5.0 TheBrainPaperTrader/2.0"}
WINDOW_HOURS = 24
PARTS = ("chatter", "news", "searches", "volume", "leverage")
MAX_TEXTS = 20          # posts and headlines kept per coin for the model to read
READ_TOP, READ_RISING, READ_MAX = 12, 4, 18   # which coins the model reads each round
READ_MAX_AGE_HOURS = 6  # the trading cycle uses a read this fresh
RAN = {"change_24h_pct": 20.0, "change_7d_pct": 40.0, "roc_20d_pct": 50.0, "rsi_daily": 75.0}

# Names to search for besides the ticker. CoinGecko's own names are used for the rest, unless they are ordinary
# words (then only the $TICKER cashtag or the distinctive name below counts).
ALIASES = {
    "AERO": ["Aerodrome"], "ATOM": ["Cosmos Hub", "Cosmos ecosystem"], "AVAX": ["Avalanche network", "Avalanche C-Chain"],
    "AVNT": ["Avantis"], "BAT": ["Basic Attention Token"],
    "BIO": ["Bio Protocol"], "CC": ["Canton Network", "Canton Coin"], "CHIP": ["USD.AI"], "COMP": ["Compound Finance"],
    "EIGEN": ["EigenLayer", "EigenCloud"], "FET": ["Fetch.ai", "ASI Alliance"], "FLR": ["Flare Network"],
    "GRAM": ["Toncoin"], "HYPE": ["Hyperliquid"], "IMX": ["Immutable X"], "LIT": ["Lighter DEX"], "MEGA": ["MegaETH"],
    "MEW": ["cat in a dogs world"], "NEAR": ["NEAR Protocol"], "OP": ["Optimism network", "OP Mainnet"],
    "ORCA": ["Orca DEX"], "QNT": ["Quant Network"], "RENDER": ["Render Network"], "SENT": ["Sentient AGI", "Sentient Foundation"], "SHIB": ["Shiba Inu coin"],
    "SKR": ["Solana Seeker"], "SKY": ["Sky Protocol"], "SYRUP": ["Maple Finance"], "TRUMP": ["Official Trump"],
    "VIRTUAL": ["Virtuals Protocol"], "VVV": ["Venice AI"], "W": ["Wormhole"], "WIF": ["dogwifhat"],
    "WLFI": ["World Liberty Financial"], "XLM": ["Stellar Lumens", "Stellar network"], "XPL": ["Plasma XPL"], "ZRO": ["LayerZero"], "ZRX": ["0x Protocol"],
}
# CoinGecko names that are ordinary words or too short to search for on their own.
GENERIC_NAMES = {"aster", "bio protocol", "canton", "chip", "compound", "flare", "immutable", "lighter", "mantle",
                 "optimism", "orca", "plasma", "quant", "re", "render", "seeker", "sei", "sky", "sui", "zora", "cash cat",
                 "gram", "bnb", "xrp", "floki", "usd.ai", "veranta", "official trump", "venice token",
                 "avalanche", "stellar", "sentient", "cosmos hub", "shiba inu", "moo deng"}
# Tickers that are ordinary words or names in headlines: only "$TICKER" counts for these, not the bare word.
NO_BARE_TICKER = {"W", "RE", "CC", "OP", "SKY", "SENT", "CHIP", "BIO", "LIT", "MEGA", "GRAM", "BILL", "LINK", "DOT",
                  "UNI", "COMP", "HYPE", "TRUMP", "RAY", "NEAR", "ORCA", "PEPE", "SEI", "SUI", "ONDO", "ASTER", "AERO",
                  "ZORA", "FET", "CASHCAT", "PENGU", "POPCAT", "BONK", "MEW", "WIF", "VIRTUAL", "RENDER", "STRK"}

_building = threading.Lock()


def coins() -> list[str]:
    skip = set(config.rules()["crypto"]["stablecoins_excluded_from_scan"])
    return [c for c in config.rules()["crypto"]["robinhood_us_coins"] if c not in skip]


def _clean_name(name: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", name or "").strip()


def terms(ticker: str, cg_name: str | None) -> list[str]:
    """Distinctive names for a coin (case-insensitive)."""
    out = list(ALIASES.get(ticker, []))
    for raw in (cg_name or "", *re.findall(r"\(prev\. ([^)]+)\)", cg_name or "")):
        n = _clean_name(raw)
        if len(n) >= 4 and n.lower() not in GENERIC_NAMES and n.upper() != ticker and n not in out:
            out.append(n)
    return out


def matcher(ticker: str, cg_name: str | None):
    """A function text -> bool: does this text name the coin? "$TICKER" always counts; the bare ticker counts only
    in capitals and only when it isn't an ordinary word; distinctive names count in any case."""
    pats = [re.compile(r"(?<![\w$])\$" + re.escape(ticker) + r"\b", re.I)]
    if len(ticker) >= 3 and ticker not in NO_BARE_TICKER:
        pats.append(re.compile(r"(?<![\w$#@])" + re.escape(ticker) + r"\b"))
    for t in terms(ticker, cg_name):
        pats.append(re.compile(r"(?<![\w])" + re.escape(t) + r"(?![\w])", re.I))
    return lambda text: any(p.search(text or "") for p in pats)


def _get(url: str, timeout: int = 20) -> bytes:
    import urllib.request
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def _when(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        d = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _strip(h: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


def parse_feed(raw: bytes) -> list[dict]:
    """RSS 2.0 or Atom -> [{title, text, url, at}]."""
    root = ET.fromstring(raw)
    a = "{http://www.w3.org/2005/Atom}"
    out = []
    for it in root.iter("item"):
        out.append({"title": _strip(it.findtext("title") or ""), "text": _strip(it.findtext("description") or "")[:600],
                    "url": it.findtext("link") or "", "at": _when(it.findtext("pubDate"))})
    for e in root.iter(a + "entry"):
        link = e.find(a + "link")
        out.append({"title": _strip(e.findtext(a + "title") or ""), "text": _strip(e.findtext(a + "content") or "")[:600],
                    "url": link.get("href") if link is not None else "",
                    "at": _when(e.findtext(a + "published") or e.findtext(a + "updated"))})
    return out


def _recent(items: list[dict], since: datetime) -> list[dict]:
    return [x for x in items if x["at"] is None or x["at"] >= since]


def reddit(since: datetime, errors: dict) -> list[dict]:
    """The newest posts across the crypto boards, in ONE request (Reddit refuses more than about one a minute)."""
    try:
        got = parse_feed(_get(f"https://www.reddit.com/r/{'+'.join(REDDIT)}/new/.rss?limit=100"))
        return [{**x, "source": "Reddit"} for x in _recent(got, since)]
    except Exception as exc:
        errors["Reddit"] = str(exc)[:120]
        return []


def news(since: datetime, errors: dict) -> list[dict]:
    items = []
    for name, url in NEWS.items():
        try:
            items += [{**x, "source": name} for x in _recent(parse_feed(_get(url)), since)]
        except Exception as exc:
            errors[name] = str(exc)[:120]
    return items


def bluesky(ticker: str, names: list[str], since: datetime, match, errors: dict) -> list[dict]:
    """Bluesky posts in the window naming the coin: one search for $TICKER and one for its main name. Chatter counts
    the different PEOPLE posting, so one spam bot posting all day counts once."""
    seen, out = set(), []
    for q in [f"${ticker}"] + names[:1]:
        qs = urllib.parse.urlencode({"q": q, "sort": "latest", "limit": 100,
                                     "since": since.strftime("%Y-%m-%dT%H:%M:%SZ")})
        try:
            d = json.loads(_get(f"{BLUESKY}?{qs}"))
        except Exception as exc:
            errors["Bluesky"] = str(exc)[:120]
            return out
        for p in d.get("posts", []):
            text = (p.get("record") or {}).get("text", "")
            if p.get("uri") in seen or not match(text):
                continue
            seen.add(p.get("uri"))
            handle = (p.get("author") or {}).get("handle", "")
            rkey = str(p.get("uri", "")).rsplit("/", 1)[-1]
            out.append({"title": text[:200], "text": "", "source": "Bluesky", "author": handle,
                        "url": f"https://bsky.app/profile/{handle}/post/{rkey}", "at": _when(p.get("indexedAt"))})
        time.sleep(0.25)
    return out


def okx(errors: dict) -> dict[str, dict]:
    """Base -> {oi_usd, funding_8h_pct} from OKX perpetual swaps (two requests for every coin)."""
    out: dict[str, dict] = {}
    try:
        for r in json.loads(_get(OKX_OI)).get("data", []):
            base, quote_ = r["instId"].split("-")[:2]
            if r.get("oiUsd") in (None, "") or quote_ not in ("USDT", "USD"):
                continue
            cur = out.setdefault(base, {})
            if quote_ == "USDT" or "oi_usd" not in cur:   # prefer the USDT-margined swap, the bigger market
                cur["oi_usd"] = float(r["oiUsd"])
    except Exception as exc:
        errors["OKX open interest"] = str(exc)[:120]
    try:
        for r in json.loads(_get(OKX_FUNDING)).get("data", []):
            base, quote_ = r["instId"].split("-")[:2]
            if quote_ == "USDT" and r.get("fundingRate") not in (None, ""):
                out.setdefault(base, {})["funding_8h_pct"] = round(float(r["fundingRate"]) * 100, 4)
    except Exception as exc:
        errors["OKX funding"] = str(exc)[:120]
    return out


def _texts(news_items: list[dict], reddit_items: list[dict], bsky_items: list[dict]) -> list[dict]:
    """What the model reads for one coin: headlines first, then Reddit, then one post per Bluesky account."""
    seen_auth, out = set(), []
    for x in news_items + reddit_items + bsky_items:
        if x.get("author"):
            if x["author"] in seen_auth:
                continue
            seen_auth.add(x["author"])
        body = x["title"] + (" | " + x["text"][:200] if x.get("text") else "")
        out.append({"source": x["source"], "text": body[:280], "url": x["url"]})
    return out[:MAX_TEXTS]


def ranks(values: dict[str, float | None]) -> dict[str, float]:
    """Percentile rank 0..100 among the coins that have a value (ties share their average rank)."""
    have = sorted((v, k) for k, v in values.items() if v is not None)
    n = len(have)
    out: dict[str, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and have[j + 1][0] == have[i][0]:
            j += 1
        r = ((i + j) / 2) / (n - 1) * 100 if n > 1 else 50.0
        for k in range(i, j + 1):
            out[have[k][1]] = round(r, 1)
        i = j + 1
    return out


def history(hours: float = 7 * 24) -> list[dict]:
    """Past Buzz reports, oldest first."""
    since = (config.now_utc() - timedelta(hours=hours)).isoformat()
    with db.session() as con:
        rows = con.execute("SELECT report_json FROM buzz_reports WHERE created_at>=? ORDER BY id", (since,)).fetchall()
    return [json.loads(r["report_json"]) for r in rows]


def build() -> dict:
    """Measure every coin now and save the report."""
    started = time.time()
    now = config.now_utc()
    since = now - timedelta(hours=WINDOW_HOURS)
    errors: dict[str, str] = {}
    market = crypto.market()
    tickers = coins()
    match = {t: matcher(t, (market.get(t) or {}).get("name")) for t in tickers}
    posts = reddit(since, errors)
    heads = news(since, errors)
    try:
        trending = context.trending()
    except Exception as exc:
        trending, errors["CoinGecko trending"] = [], str(exc)[:120]
    fut = okx(errors)
    past = history()
    day_ago = [r for r in past if 20 <= (now - datetime.fromisoformat(r["created_at"])).total_seconds() / 3600 <= 28]
    ref = {c["symbol"]: c for c in (day_ago[0]["coins"] if day_ago else [])}

    rows = []
    for t in tickers:
        m = market.get(t) or {}
        sym = f"{t}-USD"
        rd = [x for x in posts if match[t](x["title"] + " " + x["text"])]
        nw = [x for x in heads if match[t](x["title"] + " " + x["text"])]
        bs = bluesky(t, terms(t, m.get("name")), since, match[t], errors) if "Bluesky" not in errors else []
        vols = [c["volume_24h"] for r in past for c in r["coins"]
                if c["symbol"] == sym and c.get("volume_24h") and (now - datetime.fromisoformat(r["created_at"])).total_seconds() > 2 * 3600]
        f = fut.get(t, {})
        prev = ref.get(sym, {})
        rows.append({
            "symbol": sym, "name": m.get("name") or t, "price": m.get("current_price"),
            "change_24h_pct": m.get("price_change_percentage_24h_in_currency"),
            "change_7d_pct": m.get("price_change_percentage_7d_in_currency"),
            "reddit": len(rd), "bluesky": len({x["author"] for x in bs}), "bluesky_posts": len(bs),
            "bluesky_capped": len(bs) >= 100, "news": len(nw),
            "trending_rank": trending.index(t) + 1 if t in trending else None,
            "volume_24h": m.get("total_volume"), "market_cap": m.get("market_cap"),
            "volume_vs_7d": round(m["total_volume"] / (sum(vols) / len(vols)), 2) if vols and m.get("total_volume") and len(vols) >= 6 else None,
            "oi_usd": f.get("oi_usd"), "funding_8h_pct": f.get("funding_8h_pct"),
            "oi_change_24h_pct": round((f["oi_usd"] / prev["oi_usd"] - 1) * 100, 1)
            if f.get("oi_usd") and prev.get("oi_usd") else None,
            "samples": [{"source": x["source"], "title": x["title"][:160], "url": x["url"]}
                        for x in (nw[:2] + rd[:2] + bs[:2])][:4],
            "texts": _texts(nw, rd, bs),
        })

    n_trend = max(len(trending), 1)
    raw = {
        "chatter": {r["symbol"]: float(r["reddit"] + r["bluesky"]) for r in rows},
        "news": {r["symbol"]: float(r["news"]) for r in rows},
        "searches": {r["symbol"]: (1 - (r["trending_rank"] - 1) / n_trend) if r["trending_rank"] else 0.0 for r in rows},
        "volume": {r["symbol"]: r["volume_vs_7d"] for r in rows},
        "leverage": {r["symbol"]: r["oi_change_24h_pct"] for r in rows},
    }
    ranked = {k: ranks(v) for k, v in raw.items()}
    past_buzz: dict[str, list[float]] = {}
    for r in past:
        for c in r["coins"]:
            if c.get("buzz") is not None:
                past_buzz.setdefault(c["symbol"], []).append(c["buzz"])
    for r in rows:
        parts = {k: ranked[k][r["symbol"]] for k in PARTS if r["symbol"] in ranked[k]}
        r["parts"] = parts
        r["buzz"] = round(sum(parts.values()) / len(parts), 1) if parts else None
        hist = past_buzz.get(r["symbol"], [])
        r["buzz_change"] = round(r["buzz"] - sum(hist) / len(hist), 1) if len(hist) >= 3 and r["buzz"] is not None else None
    rows.sort(key=lambda r: -(r["buzz"] or 0))
    report = {"created_at": config.now_iso(), "window_hours": WINDOW_HOURS, "coins": rows,
              "to_read": choose_reads(rows), "reads": {},
              "sources": {"reddit_posts": len(posts), "news_headlines": len(heads), "trending": trending,
                          "okx_coins": len(fut), "history_reports": len(past)},
              "errors": errors, "seconds": round(time.time() - started, 1)}
    with db.session() as con:
        con.execute("INSERT INTO buzz_reports(created_at, report_json) VALUES(?,?)",
                    (report["created_at"], json.dumps(report)))
    return report


def _held_coins() -> list[str]:
    from . import engine, ledger
    with db.session() as con:
        exp = engine.active_experiment(con)
        return [s for s in ledger.positions(con, exp["id"]) if s.endswith("-USD")] if exp else []


def choose_reads(rows: list[dict]) -> list[str]:
    """Holdings, the most-talked-about coins and the fastest-rising ones, if there is anything to read."""
    has_text = {r["symbol"] for r in rows if r.get("texts")}
    try:
        held = _held_coins()
    except Exception:
        held = []
    top = [r["symbol"] for r in rows][:READ_TOP]
    rising = [r["symbol"] for r in sorted((r for r in rows if r.get("buzz_change") is not None),
                                          key=lambda r: -r["buzz_change"])][:READ_RISING]
    out = []
    for s in held + top + rising:
        if s in has_text and s not in out:
            out.append(s)
    return out[:READ_MAX]


def technicals() -> dict[str, dict]:
    """Symbol -> the Crypto Report's code-measured price action, technicals and 10-day odds, compact."""
    rep = crypto_report.latest() or {}
    out = {}
    for c in rep.get("coins", []):
        t = c.get("technicals") or {}
        d = t.get("daily") or {}
        lad = (c.get("ladder") or {}).get("10") or {}
        out[c["symbol"]] = {
            "price": {"change_24h_pct": c.get("change_24h_pct"), "change_7d_pct": c.get("change_7d_pct"),
                      "roc_20d_pct": d.get("roc_20d_pct"), "from_high_pct": d.get("from_high_pct"),
                      "rsi_daily": d.get("rsi14"), "rsi_15m": t.get("rsi14")},
            "technicals": {"label": t.get("label"), "regime": t.get("regime"), "trends": t.get("trends"),
                           "composite_score": t.get("composite_score"), "breakout": t.get("breakout")},
            "odds": {"hold_days": 10, "p_target": lad.get("p_target"), "p_stop": lad.get("p_stop"),
                     "ev_pct": lad.get("ev_pct"), "beats_cash": lad.get("beats_cash"),
                     "low_confidence": lad.get("low_confidence")},
            "crypto_report_call": (c.get("recommendation") or {}).get("action"),
            "measured_at": rep.get("created_at")}
    return out


def already_ran(price: dict) -> str | None:
    """Code's own check: has this coin already made a big move?"""
    names = {"change_24h_pct": "24 hours", "change_7d_pct": "7 days", "roc_20d_pct": "20 days"}
    for k, lim in RAN.items():
        v = price.get(k)
        if v is not None and v >= lim:
            return f"daily RSI {v:.0f} (overbought)" if k == "rsi_daily" else f"up {v:+.0f}% in {names[k]}"
    return None


def read_coin(coin: dict, tech: dict | None) -> dict:
    """One model call: read everything said about this coin and weigh it against the technicals."""
    tech = tech or {"price": {"change_24h_pct": coin.get("change_24h_pct"), "change_7d_pct": coin.get("change_7d_pct")}}
    flag = already_ran(tech["price"])
    data = {"coin": {"symbol": coin["symbol"], "name": coin["name"]},
            "attention": {k: coin.get(k) for k in ("buzz", "buzz_change", "parts", "reddit", "news", "trending_rank",
                                                    "volume_vs_7d", "oi_change_24h_pct", "funding_8h_pct")}
            | {"bluesky_accounts": coin.get("bluesky")},
            **{k: v for k, v in tech.items() if k != "measured_at"},
            "code_flags": {"already_ran": flag},
            "items": [f"{i + 1}. [{x['source']}] {x['text']}" for i, x in enumerate(coin.get("texts") or [])]}
    started = time.time()
    model = config.cfg()["models"][llm.STAGE_MODEL["buzz_reader"]]
    try:
        out = llm.BuzzRead.model_validate(llm.call("buzz_reader", llm.BUZZ_READ_PROMPT, data,
                                                   llm.BUZZ_READ_SCHEMA)).model_dump()
    except Exception:
        timing.record("buzz_read", time.time() - started, {"model": model}, ok=False)
        raise
    timing.record("buzz_read", time.time() - started, {"model": model})
    out = apply_rules(out, tech, flag)
    out.update(read_at=config.now_iso(), items_read=len(data["items"]), model=model,
               seconds=round(time.time() - started, 1))
    return out


def apply_rules(out: dict, tech: dict, flag: str | None) -> dict:
    """Hold a read to its own rules: hype alone never earns consider_buy, and neither does a move already made."""
    out["confidence"] = round(max(0.0, min(1.0, out["confidence"])), 2)
    beats = (tech.get("odds") or {}).get("beats_cash")
    if out["call"] == "consider_buy" and flag and (out["already_priced_in"] == "yes" or beats is False):
        out["code_note"] = (f"Code changed consider_buy to avoid_chasing: it is already {flag} and "
                            + ("the read itself says the move is priced in." if out["already_priced_in"] == "yes"
                               else "its measured odds don't beat cash."))
        out["call"] = "avoid_chasing"
    weak = [why for bad, why in (
        (out["chatter_quality"] not in ("organic", "news_driven"), f"the chatter is {out['chatter_quality'].replace('_', ' ')}"),
        (out["catalyst"].strip().lower().startswith("none"), "it found no real catalyst"),
        (out["stage"] not in ("early", "building"), f"the stage is {out['stage']}"),
        (out["technicals_agree"] == "no", "the technicals don't agree")) if bad]
    if out["call"] == "consider_buy" and weak:
        out["code_note"] = "Code changed consider_buy to watch: " + " and ".join(weak) + "."
        out["call"] = "watch"
    out["already_ran"] = flag
    return out


def _save(report: dict) -> None:
    body = {k: v for k, v in report.items() if k != "id"}
    with db.session() as con:
        con.execute("UPDATE buzz_reports SET report_json=? WHERE id=?", (json.dumps(body), report["id"]))


def read_pending(max_coins: int = 3, busy=lambda: False) -> int:
    """Read the next few coins of the latest report while the models are free. Returns how many were read."""
    rep = latest()
    if not rep or not rep.get("to_read") or not _building.acquire(blocking=False):
        return 0
    try:
        tech = technicals()
        coins_by = {c["symbol"]: c for c in rep["coins"]}
        done = 0
        for sym in rep["to_read"]:
            if sym in rep["reads"] or sym not in coins_by:
                continue
            if done >= max_coins or busy():
                break
            try:
                r = read_coin(coins_by[sym], tech.get(sym))
            except Exception as exc:
                r = {"error": str(exc)[:200], "read_at": config.now_iso()}
            rep["reads"][sym] = r
            _save(rep)
            if "error" not in r:
                with db.session() as con:
                    memory.write(con, "asset", sym, "buzz_read",
                                 f"Buzz read: {r['call']} ({r['stage']}, priced in: {r['already_priced_in']}); "
                                 f"catalyst: {r['catalyst'][:90]}; {r['reasoning'][:120]}")
            done += 1
        return done
    finally:
        _building.release()


def reads_for(symbols: list[str] | None = None, max_age_hours: float = READ_MAX_AGE_HOURS) -> dict[str, dict]:
    """The freshest read per coin (from the last few reports), compact, for the trading cycle."""
    since = (config.now_utc() - timedelta(hours=max_age_hours)).isoformat()
    with db.session() as con:
        rows = con.execute("SELECT report_json FROM buzz_reports WHERE created_at>=? ORDER BY id DESC LIMIT 4",
                           (since,)).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        rep = json.loads(row["report_json"])
        buzz_of = {c["symbol"]: c.get("buzz") for c in rep["coins"]}
        for sym, r in (rep.get("reads") or {}).items():
            if sym in out or "error" in r or r.get("read_at", "") < since or (symbols and sym not in symbols):
                continue
            out[sym] = {"call": r["call"], "stage": r["stage"], "already_priced_in": r["already_priced_in"],
                        "technicals_agree": r["technicals_agree"], "sentiment": r["sentiment"],
                        "chatter_quality": r["chatter_quality"], "catalyst": r["catalyst"][:160],
                        "red_flags": r["red_flags"][:120], "reasoning": r["reasoning"][:300],
                        "confidence": r["confidence"], "buzz": buzz_of.get(sym), "already_ran": r.get("already_ran"),
                        "read_at": r["read_at"][:16]}
    return out


def picks(limit: int = 3) -> dict[str, str]:
    """Coins read as consider_buy (intraday Buzz read, or the daily deep read when no fresher read disagrees):
    symbol -> why, for a seat on the trading cycle's shortlist."""
    from . import deep
    fresh, daily = reads_for(), deep.reads_for()
    good = [(s, r, "Buzz read") for s, r in fresh.items() if r["call"] == "consider_buy"]
    good += [(s, r, "Deep read") for s, r in daily.items() if r["call"] == "consider_buy" and s not in fresh]
    good.sort(key=lambda x: -x[1]["confidence"])
    return {s: f"{src}: {r['stage']} attention, catalyst: {r['catalyst'][:80]}" for s, r, src in good[:limit]}


def refresh() -> dict | None:
    if not _building.acquire(blocking=False):
        return None
    try:
        return build()
    finally:
        _building.release()


def building() -> bool:
    return _building.locked()


def latest() -> dict | None:
    with db.session() as con:
        r = con.execute("SELECT id, report_json FROM buzz_reports ORDER BY id DESC LIMIT 1").fetchone()
    return {**json.loads(r["report_json"]), "id": r["id"]} if r else None


def due(every_minutes: int) -> bool:
    last = latest()
    return not last or (config.now_utc() - datetime.fromisoformat(last["created_at"])).total_seconds() >= every_minutes * 60
