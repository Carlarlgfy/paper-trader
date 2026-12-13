"""Evidence collectors (news, public discussion, SEC filings, macro) and compaction for prompts.

Missing or rate-limited sources are recorded as unavailable, never treated as neutral.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ETXML
from datetime import datetime, timedelta

from . import config, db, market_calendar, marketdata

UA = {"User-Agent": "Mozilla/5.0 TheBrainPaperTrader/2.0"}
_backoff: dict[str, float] = {}      # source -> unix time when retry is allowed
_backoff_lock = threading.Lock()
BACKOFF_SECONDS = {"Reddit public RSS": 3600, "default": 900}
collection_lock = threading.Lock()


def _blocked(source: str) -> bool:
    with _backoff_lock:
        return _backoff.get(source, 0) > time.time()


def _note_failure(source: str, exc: Exception) -> None:
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (429, 403, 503):
        with _backoff_lock:
            _backoff[source] = time.time() + BACKOFF_SECONDS.get(source, BACKOFF_SECONDS["default"])


def fetch_rss(url: str, source: str, limit: int = 4) -> list[dict]:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as response:
        root = ETXML.fromstring(response.read())
    items: list[dict] = []
    if root.tag.endswith("feed"):
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for entry in root.findall("a:entry", ns)[:limit]:
            link = entry.find("a:link", ns)
            items.append({"source": source,
                          "title": (entry.findtext("a:title", default="", namespaces=ns) or "").strip(),
                          "url": link.attrib.get("href", "") if link is not None else "",
                          "published": (entry.findtext("a:updated", default="", namespaces=ns) or "").strip()})
    else:
        for entry in root.findall(".//item")[:limit]:
            items.append({"source": source, "title": (entry.findtext("title") or "").strip(),
                          "url": (entry.findtext("link") or "").strip(),
                          "published": (entry.findtext("pubDate") or "").strip()})
    return [x for x in items if x["title"]]


# Source credibility (0-1): established newsrooms and official filings high; press releases, opinion/clickbait
# and social posts low. Matched against the publisher name (Google News "Headline - Publisher") or the link.
CREDIBILITY = [
    (0.95, "official/top newsroom", ("sec.gov", "reuters", "bloomberg", "associated press", "apnews", "ap news",
                                     "wall street journal", "wsj", "financial times", "ft.com", "federalreserve",
                                     "bls.gov", "bureau of labor")),
    (0.85, "major financial press", ("cnbc", "barron", "marketwatch", "the economist", "nikkei", "axios", "coindesk",
                                     "the block", "fortune", "new york times", "nytimes", "washington post")),
    (0.65, "financial media", ("yahoo finance", "business insider", "investopedia", "seeking alpha", "decrypt",
                               "forbes", "the verge", "techcrunch", "coin bureau")),
    (0.5, "company press release (the company talking about itself)", ("globenewswire", "pr newswire", "prnewswire",
                                                                        "business wire", "businesswire", "accesswire")),
    (0.5, "aggregator/analysis site", ("benzinga", "zacks", "tipranks", "cointelegraph", "investing.com", "fxstreet")),
    (0.35, "opinion/clickbait-prone", ("motley fool", "fool.com", "investorplace", "24/7 wall st", "marketbeat",
                                       "gurufocus", "ainvest", "simply wall st", "finbold")),
    (0.2, "social media / anonymous", ("reddit", "twitter", "x.com", "stocktwits", "tiktok", "youtube")),
]


def credibility(source: str, title: str = "", url: str = "") -> tuple[float, str, str]:
    """(score, tier, publisher) for one evidence item."""
    publisher = title.rsplit(" - ", 1)[1].strip() if " - " in title else source
    hay = f"{publisher} {url} {source}".lower()
    for score, tier, needles in CREDIBILITY:
        if any(n in hay for n in needles):
            return score, tier, publisher
    return 0.4, "unknown publisher", publisher


def _norm(title: str) -> str:
    title = re.sub(r"\s+-\s+[^-]{2,40}$", "", title)  # strip " - Publisher"
    return re.sub(r"[^a-z0-9 ]", "", title.lower())[:80]


def dedupe(items: list[dict]) -> list[dict]:
    seen, out = set(), []
    for it in items:
        key = _norm(it["title"])
        if key and key not in seen:
            seen.add(key)
            out.append(it)
    return out


def fetch_symbol_evidence(symbol: str) -> dict:
    crypto = symbol.endswith("-USD")
    topic = f"{symbol[:-4]} crypto" if crypto else f"{symbol} stock"
    q = urllib.parse.quote(f"{topic} when:1d")
    feeds = [
        (f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en", "Google News", "news", 5),
        ("https://feeds.finance.yahoo.com/rss/2.0/headline?" +
         urllib.parse.urlencode({"s": symbol, "region": "US", "lang": "en-US"}), "Yahoo Finance", "news", 5),
        ("https://www.reddit.com/search.rss?" +
         urllib.parse.urlencode({"q": topic, "sort": "new", "t": "day"}), "Reddit public RSS", "discussion", 4),
    ]
    result = {"symbol": symbol, "news": [], "discussion": [], "errors": []}
    for url, source, bucket, limit in feeds:
        if _blocked(source):
            result["errors"].append(f"{source}: skipped (rate-limit backoff)")
            continue
        try:
            result[bucket].extend(fetch_rss(url, source, limit))
        except Exception as exc:
            _note_failure(source, exc)
            result["errors"].append(f"{source}: {exc}")
    result["news"] = dedupe(result["news"])
    result["discussion"] = dedupe(result["discussion"])
    return result


def fetch_sec_filings(symbols: list[str]) -> dict:
    contact = config.cfg().get("sec_contact") or "local-paper-research"
    headers = {"User-Agent": f"TheBrainPaperTrader/2.0 {contact}"}
    tickers = marketdata.http_json("https://www.sec.gov/files/company_tickers.json", headers=headers)
    lookup = {str(v.get("ticker", "")).upper(): v for v in tickers.values()}
    output: dict[str, list[dict]] = {}
    for symbol in symbols:
        item = lookup.get(symbol)
        if not item:
            output[symbol] = []  # ETFs have no company filings
            continue
        cik = str(item["cik_str"]).zfill(10)
        try:
            filing = marketdata.http_json(f"https://data.sec.gov/submissions/CIK{cik}.json", headers=headers)
            recent = filing.get("filings", {}).get("recent", {})
            rows = []
            for i, form in enumerate(recent.get("form", [])):
                if form not in {"10-K", "10-Q", "8-K", "4"}:
                    continue
                accession = recent.get("accessionNumber", [""])[i]
                rows.append({
                    "form": form, "filed": recent.get("filingDate", [""])[i],
                    "description": recent.get("primaryDocDescription", [""])[i],
                    "url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
                           f"{recent.get('primaryDocument', [''])[i]}",
                })
                if len(rows) >= 4:
                    break
            output[symbol] = rows
        except Exception as exc:
            output[symbol] = [{"error": str(exc)}]
    return output


def collect(symbols: list[str]) -> dict:
    gathered = {"collected_at": config.now_iso(), "symbols": {}, "sec_filings": {}, "macro": {}}
    for symbol in symbols:
        gathered["symbols"][symbol] = fetch_symbol_evidence(symbol)
    try:
        gathered["sec_filings"] = fetch_sec_filings(symbols)
    except Exception as exc:
        gathered["sec_error"] = str(exc)
    quotes, errors = marketdata.fetch_quotes(["^VIX", "^TNX"])
    gathered["macro"] = {s: {"price": q["price"], "prev_close": q.get("prev_close"), "quote_ts": q.get("quote_ts")}
                         for s, q in quotes.items()}
    if errors:
        gathered["macro_error"] = errors
    return gathered


def health(evidence: dict) -> dict:
    news = discussion = source_errors = filings = 0
    for item in evidence.get("symbols", {}).values():
        news += len(item.get("news", []))
        discussion += len(item.get("discussion", []))
        source_errors += len(item.get("errors", []))
    for rows in evidence.get("sec_filings", {}).values():
        filings += sum(1 for r in rows if "error" not in r)
        source_errors += sum(1 for r in rows if "error" in r)
    source_errors += int("sec_error" in evidence) + len(evidence.get("macro_error") or {})
    return {"news_items": news, "discussion_items": discussion, "sec_filings": filings,
            "macro_series": len(evidence.get("macro", {})), "source_errors": source_errors}


def collection_label(ts: datetime | None = None) -> str:
    """Honest label for a scheduled collection (fixes late 'pre-market' snapshots)."""
    ts = ts or config.now_utc()
    bounds = market_calendar.session(market_calendar.market_date(ts))
    if not bounds:
        return "non-trading-day"
    if ts < bounds[0]:
        return "pre-market"
    if ts < bounds[1]:
        return "intraday"
    return "post-market"


def collect_and_store(trigger: str, symbols: list[str]) -> dict:
    with collection_lock:
        started = config.now_iso()
        try:
            ev = collect(symbols)
            h = health(ev)
            with db.session() as con:
                con.execute("INSERT INTO data_collections(ts,trigger,status,watchlist,payload,source_health) "
                            "VALUES(?,?,?,?,?,?)", (started, trigger, "OK", json.dumps(symbols), json.dumps(ev),
                                                   json.dumps(h)))
                db.event(con, "INFO", "DATA", f"Evidence collected ({trigger})", h)
            return ev
        except Exception as exc:
            with db.session() as con:
                con.execute("INSERT INTO data_collections(ts,trigger,status,watchlist,error) VALUES(?,?,?,?,?)",
                            (started, trigger, "ERROR", json.dumps(symbols), str(exc)))
                db.event(con, "ERROR", "DATA", f"Evidence collection failed ({trigger})", {"error": str(exc)})
            raise


def latest(max_age_minutes: int | None = None, symbols: list[str] | None = None) -> dict | None:
    with db.session() as con:
        r = con.execute("SELECT * FROM data_collections WHERE status='OK' ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return None
    out = dict(r)
    if max_age_minutes is not None and config.now_utc() - datetime.fromisoformat(out["ts"]) > timedelta(minutes=max_age_minutes):
        return None
    try:
        out["payload"] = json.loads(out["payload"] or "{}")
        out["source_health"] = json.loads(out["source_health"] or "{}")
    except json.JSONDecodeError:
        return None
    if symbols and not set(symbols) <= set(out["payload"].get("symbols", {})):
        return None
    return out


def compact(evidence: dict, symbols: list[str]) -> dict:
    """Small, prompt-sized view. Each item gets an id the models can cite."""
    out: dict = {"collected_at": evidence.get("collected_at"), "symbols": {}, "macro": evidence.get("macro", {}),
                 "unavailable": []}
    for sym in symbols:
        item = evidence.get("symbols", {}).get(sym)
        if not item:
            out["unavailable"].append(f"{sym}: no evidence collected")
            continue
        raw_news = []
        for n in item.get("news", []):
            score, tier, pub = credibility(n.get("source", ""), n.get("title", ""), n.get("url", ""))
            raw_news.append((score, tier, pub, n))
        raw_news.sort(key=lambda x: -x[0])  # most credible first
        news = [{"id": f"{sym}-N{i + 1}", "title": n["title"][:160], "publisher": pub, "credibility": score,
                 "source_tier": tier, "published": n["published"]} for i, (score, tier, pub, n) in enumerate(raw_news[:6])]
        talk = [{"id": f"{sym}-D{i + 1}", "title": d["title"][:140], "credibility": 0.2,
                 "source_tier": "social media / anonymous"} for i, d in enumerate(item.get("discussion", [])[:3])]
        filings = [{"id": f"{sym}-F{i + 1}", "form": f["form"], "filed": f["filed"], "description": f.get("description", ""),
                    "credibility": 0.95, "source_tier": "official SEC filing"}
                   for i, f in enumerate(evidence.get("sec_filings", {}).get(sym, [])[:3]) if "error" not in f]
        out["symbols"][sym] = {"news": news, "discussion": talk, "filings": filings}
        out["unavailable"] += [e for e in item.get("errors", [])]
    if evidence.get("sec_error"):
        out["unavailable"].append("SEC filings: " + evidence["sec_error"])
    return out
