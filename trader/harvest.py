"""All-day data harvest: take in as much free market and chatter data as possible, boil each day down, then delete it.

Runs as its own service (systemd/thebrain-paper-trader-harvest.service: `python -m trader.harvest`), so the heavy
streams never slow the app. All day it writes raw data to data/raw/<UTC date>/ (gzip JSON lines):
  - bluesky:  the whole Bluesky firehose (every new post, about 4 GB a day) is read live; every post that names a
              Robinhood coin is kept with its author,
  - trades:   every trade on Coinbase for the ~80 Robinhood coins it lists (taker side, price, size), plus OKX for
              the few coins Coinbase doesn't list,
  - books:    the full Coinbase order book of each coin is kept live in memory from its level-2 stream; once a
              minute the spread, the money waiting within 0.5/1/2% of the price on each side, and the imbalance are
              written down (OKX's top 5 levels for the others),
  - reddit:   new posts AND comments on the crypto boards, every couple of minutes,
  - news:     crypto newsrooms and Watcher.Guru, every 10 minutes,
  - futures:  open interest and funding for every coin with an OKX perpetual, every 5 minutes.
Bytes received and kept per source go to stats.json in the day's folder (shown in the Buzz tab).

Shortly after each UTC day ends, `process(day)` turns that day's raw files into one compact summary per coin
(order flow, whale trades, liquidity, futures, chatter statistics and a diverse sample of what was said), saves it to
the daily_coin_data table, and DELETES the raw folder. trader/deep.py then has the AI read every coin's day.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import math
import re
import shutil
import statistics
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import buzz, config, db

log = logging.getLogger("harvest")
JETSTREAM = "wss://jetstream2.us-east.bsky.network/subscribe?wantedCollections=app.bsky.feed.post"
COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
COINBASE_PRODUCTS = "https://api.exchange.coinbase.com/products"
OKX_WS = "wss://ws.okx.com:8443/ws/v5/public"
REDDIT_EVERY, NEWS_EVERY, FUTURES_EVERY, BOOK_EVERY = 150, 600, 300, 60
WHALE_USD = 10_000          # a single trade this big counts as a whale trade
SAMPLE_BLUESKY, SAMPLE_REDDIT, SAMPLE_NEWS = 120, 60, 40   # texts kept per coin per day for the AI to read
STALE_STREAM_SECONDS = 90   # reconnect a stream that has gone quiet this long


def raw_root() -> Path:
    return config.data_dir() / "raw"


def utc_day(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).date().isoformat()


class Sink:
    """Append-only gzip JSON-lines files per UTC day, plus byte and message counters per source."""

    def __init__(self, root: Path | None = None):
        self.root = root or raw_root()
        self.files: dict[tuple[str, str], gzip.GzipFile] = {}
        self.stats: dict[str, dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {"bytes_in": 0, "messages": 0,
                                                                                            "kept": 0}))
        self.lock = threading.Lock()
        self.part = datetime.now(timezone.utc).strftime("%H%M%S")   # each run writes its own files (see _read)
        prev = self.root / utc_day() / "stats.json"   # a restart keeps counting where the last run stopped
        if prev.exists():
            try:
                for src, v in (json.loads(prev.read_text()).get("sources") or {}).items():
                    self.stats[utc_day()][src].update(v)
            except (ValueError, OSError):
                pass

    def seen(self, source: str, nbytes: int, messages: int = 1) -> None:
        s = self.stats[utc_day()][source]
        s["bytes_in"] += nbytes
        s["messages"] += messages

    def write(self, name: str, row) -> None:
        """Rows always go to TODAY's folder (by the clock, not the row's own time), so a late row can never recreate
        a day that was already processed and deleted."""
        day = utc_day()
        with self.lock:
            f = self.files.get((day, name))
            if f is None:
                for (d, n), old in list(self.files.items()):   # a new day: close yesterday's files
                    if d != day:
                        old.close()
                        del self.files[(d, n)]
                path = self.root / day
                path.mkdir(parents=True, exist_ok=True)
                f = self.files[(day, name)] = gzip.open(path / f"{name}.{self.part}.jsonl.gz", "wt", compresslevel=5)
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
        self.stats[day][name]["kept"] += 1

    def flush(self) -> None:
        with self.lock:
            for f in self.files.values():
                f.flush()
        for day, by_source in list(self.stats.items()):
            path = self.root / day
            if not path.exists():
                continue
            stored = sum(p.stat().st_size for p in path.glob("*.jsonl.gz"))
            (path / "stats.json").write_text(json.dumps({"day": day, "updated_at": config.now_iso(),
                                                         "stored_bytes": stored, "sources": by_source}))

    def close(self) -> None:
        with self.lock:
            for f in self.files.values():
                f.close()
            self.files.clear()


# --- coin matching -------------------------------------------------------------------------------------------------
class Coins:
    """Every Robinhood coin with its matcher, plus one fast combined pattern to skip the ~99% of posts about nothing."""

    def __init__(self, names: dict[str, str] | None = None):
        self.tickers = buzz.coins()
        names = names or {}
        self.match = {t: buzz.matcher(t, names.get(t)) for t in self.tickers}
        words = {re.escape(w) for t in self.tickers for w in buzz.terms(t, names.get(t))}
        words |= {re.escape(t) for t in self.tickers if len(t) >= 3 and t not in buzz.NO_BARE_TICKER}
        self.quick = re.compile(r"\$[A-Za-z][A-Za-z0-9]{0,9}\b|\b(?:" + "|".join(sorted(words, key=len, reverse=True))
                                + r")\b", re.I)

    def find(self, text: str) -> list[str]:
        if not text or not self.quick.search(text):
            return []
        return [t for t in self.tickers if self.match[t](text)]


def coin_names() -> dict[str, str]:
    """CoinGecko names, cached on disk so a restart doesn't need CoinGecko."""
    path = raw_root() / "coin_names.json"
    try:
        from . import crypto
        names = {k: v.get("name") for k, v in crypto.market().items()}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(names))
        return names
    except Exception:
        return json.loads(path.read_text()) if path.exists() else {}


# --- streams -------------------------------------------------------------------------------------------------------
async def _forever(name: str, fn, *args):
    """Run a stream forever: reconnect after errors with a growing pause."""
    pause = 5
    while True:
        started = time.time()
        try:
            await fn(*args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("%s stopped: %r", name, exc)
        pause = 5 if time.time() - started > 300 else min(pause * 2, 300)
        await asyncio.sleep(pause)


async def firehose(sink: Sink, coins: Coins, state: dict) -> None:
    """Every new Bluesky post, live. Posts naming a coin are kept. Resumes from the last cursor after a reconnect."""
    import websockets
    url = JETSTREAM + (f"&cursor={state['cursor'] - 5_000_000}" if state.get("cursor") else "")
    async with websockets.connect(url, max_size=2 ** 22, ping_interval=30) as ws:
        while True:
            msg = await asyncio.wait_for(ws.recv(), STALE_STREAM_SECONDS)
            sink.seen("bluesky", len(msg))
            try:
                ev = json.loads(msg)
            except ValueError:
                continue
            state["cursor"] = ev.get("time_us") or state.get("cursor")
            c = ev.get("commit") or {}
            if ev.get("kind") != "commit" or c.get("operation") != "create":
                continue
            text = (c.get("record") or {}).get("text") or ""
            found = coins.find(text)
            if found:
                sink.write("bluesky", {"t": round(ev["time_us"] / 1e6), "a": ev.get("did"), "x": text[:600],
                                       "c": found, "r": c.get("rkey")})


def coinbase_products(tickers: list[str]) -> list[str]:
    from . import marketdata
    rows = marketdata.http_json(COINBASE_PRODUCTS, headers=buzz.UA)
    want = set(tickers)
    return sorted(p["id"] for p in rows if p.get("quote_currency") == "USD" and p.get("base_currency") in want
                  and p.get("status") == "online" and not p.get("trading_disabled"))


def book_metrics(bids: dict[float, float], asks: dict[float, float]) -> dict | None:
    """Spread, dollars waiting within 0.5/1/2% of the mid on each side, and the imbalance at 1%."""
    if not bids or not asks:
        return None
    bb, ba = max(bids), min(asks)
    if ba <= bb:
        return None
    mid = (bb + ba) / 2
    out = {"mid": mid, "spread_bps": round((ba - bb) / mid * 1e4, 2)}
    for pct in (0.5, 1, 2):
        lo, hi = mid * (1 - pct / 100), mid * (1 + pct / 100)
        out[f"bid_{pct:g}"] = round(sum(p * s for p, s in bids.items() if p >= lo))
        out[f"ask_{pct:g}"] = round(sum(p * s for p, s in asks.items() if p <= hi))
    tot = out["bid_1"] + out["ask_1"]
    out["imbalance_1"] = round((out["bid_1"] - out["ask_1"]) / tot, 3) if tot else 0.0
    return out


async def coinbase(sink: Sink, products: list[str]) -> None:
    """Every trade and the full order book for each product, live (Coinbase's public feed, no account)."""
    import websockets
    books: dict[str, tuple[dict, dict]] = {}
    last_sample = time.time()
    async with websockets.connect(COINBASE_WS, max_size=2 ** 26, ping_interval=30) as ws:
        await ws.send(json.dumps({"type": "subscribe", "product_ids": products,
                                  "channels": ["matches", "level2_batch"]}))
        while True:
            msg = await asyncio.wait_for(ws.recv(), STALE_STREAM_SECONDS)
            sink.seen("coinbase", len(msg))
            m = json.loads(msg)
            kind, pid = m.get("type"), m.get("product_id")
            if kind == "match":
                taker = "buy" if m["side"] == "sell" else "sell"   # Coinbase reports the MAKER's side
                ts = datetime.fromisoformat(m["time"].replace("Z", "+00:00")).timestamp()
                sink.write("trades", [round(ts, 3), pid, taker, float(m["price"]), float(m["size"])])
            elif kind == "snapshot":
                books[pid] = ({float(p): float(s) for p, s in m["bids"]}, {float(p): float(s) for p, s in m["asks"]})
            elif kind == "l2update" and pid in books:
                for side, p, s in m["changes"]:
                    book = books[pid][0 if side == "buy" else 1]
                    p, s = float(p), float(s)
                    if s == 0:
                        book.pop(p, None)
                    else:
                        book[p] = s
            if time.time() - last_sample >= BOOK_EVERY:
                last_sample = time.time()
                now = round(last_sample)
                for p, (b, a) in books.items():
                    x = book_metrics(b, a)
                    if x:
                        sink.write("books", {"t": now, "p": p, **x})


async def okx(sink: Sink, inst: list[str]) -> None:
    """Trades and the top of the book for coins Coinbase doesn't list (OKX's public feed)."""
    import websockets
    books: dict[str, dict] = {}
    last_sample = time.time()
    async with websockets.connect(OKX_WS, max_size=2 ** 24, ping_interval=25) as ws:
        args = [{"channel": "trades", "instId": i} for i in inst] + [{"channel": "books5", "instId": i} for i in inst]
        await ws.send(json.dumps({"op": "subscribe", "args": args}))
        while True:
            msg = await asyncio.wait_for(ws.recv(), STALE_STREAM_SECONDS)
            sink.seen("okx", len(msg))
            m = json.loads(msg)
            ch = (m.get("arg") or {}).get("channel")
            for d in m.get("data") or []:
                pid = d.get("instId", "").replace("-USDT", "-USD")
                if ch == "trades":
                    ts = int(d["ts"]) / 1000
                    sink.write("trades", [round(ts, 3), pid, d["side"], float(d["px"]), float(d["sz"])])
                elif ch == "books5":
                    books[pid] = d
            if time.time() - last_sample >= BOOK_EVERY:
                last_sample = time.time()
                for pid, d in books.items():
                    x = book_metrics({float(p): float(s) for p, s, *_ in d.get("bids", [])},
                                     {float(p): float(s) for p, s, *_ in d.get("asks", [])})
                    if x:
                        sink.write("books", {"t": round(last_sample), "p": pid, "top5_only": True, **x})


async def pollers(sink: Sink, coins: Coins) -> None:
    """Reddit posts and comments, news feeds and futures data on timers (blocking HTTP runs in threads)."""
    seen: dict[str, set] = defaultdict(set)
    last = {"reddit": 0.0, "news": 0.0, "futures": 0.0}
    turn = 0
    while True:
        now = time.time()
        day = utc_day(now)
        if now - last["reddit"] >= REDDIT_EVERY:
            last["reddit"] = now
            kind = ("new", "comments")[turn % 2]
            turn += 1
            url = f"https://www.reddit.com/r/{'+'.join(buzz.REDDIT)}/{kind}/.rss?limit=100"
            try:
                raw = await asyncio.to_thread(buzz._get, url)
                sink.seen("reddit", len(raw))
                for x in buzz.parse_feed(raw):
                    if x["url"] in seen["reddit"]:
                        continue
                    seen["reddit"].add(x["url"])
                    body = (x["title"] + " | " + x["text"]) if kind == "new" else x["text"]
                    found = coins.find(body)
                    if found:
                        sink.write("reddit", {"t": round(x["at"].timestamp()) if x["at"] else round(now), "k": kind,
                                              "x": body[:600], "u": x["url"], "c": found})
            except Exception as exc:
                log.info("reddit %s: %r", kind, exc)
        if now - last["news"] >= NEWS_EVERY:
            last["news"] = now
            for name, url in buzz.NEWS.items():
                try:
                    raw = await asyncio.to_thread(buzz._get, url)
                    sink.seen("news", len(raw))
                    for x in buzz.parse_feed(raw):
                        if x["url"] in seen["news"]:
                            continue
                        seen["news"].add(x["url"])
                        body = x["title"] + " | " + x["text"]
                        sink.write("news", {"t": round(x["at"].timestamp()) if x["at"] else round(now), "s": name,
                                            "x": body[:700], "u": x["url"], "c": coins.find(body)})
                except Exception as exc:
                    log.info("news %s: %r", name, exc)
        if now - last["futures"] >= FUTURES_EVERY:
            last["futures"] = now
            errors: dict = {}
            fut = await asyncio.to_thread(buzz.okx, errors)
            sink.seen("futures", sum(len(json.dumps(v)) for v in fut.values()))
            for base, v in fut.items():
                if base in coins.tickers:
                    sink.write("futures", {"t": round(now), "b": base, **v})
        if len(seen["reddit"]) > 50_000 or day != utc_day(now - 60):
            for s in seen.values():
                s.clear()
        sink.flush()
        await asyncio.sleep(20)


# --- the nightly boil-down -------------------------------------------------------------------------------------------
def _read(folder: Path, name: str):
    """Every row of one source for the day, across the part files of each run. A run that was killed leaves a file
    whose end was never written; its rows up to that point still count."""
    for path in sorted(folder.glob(f"{name}.*.jsonl.gz")):
        try:
            with gzip.open(path, "rt") as f:
                for line in f:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
        except (EOFError, OSError):
            continue


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", text.lower())[:80]


def _diverse(rows: list[dict], n: int) -> list[dict]:
    """Up to n texts spread across the day: one per author, no near-duplicates, longer posts first within an hour."""
    seen_a, seen_t, keep = set(), set(), []
    for r in sorted(rows, key=lambda r: (r["t"] // 3600, -len(r["x"]))):
        key = _norm(r["x"])
        if (r.get("a") and r["a"] in seen_a) or key in seen_t or len(r["x"]) < 25:
            continue
        seen_a.add(r.get("a"))
        seen_t.add(key)
        keep.append(r)
    if len(keep) <= n:
        return keep
    step = len(keep) / n
    return [keep[int(i * step)] for i in range(n)]


def process(day: str, root: Path | None = None, delete: bool = True) -> dict:
    """Turn one day's raw files into a summary per coin, save it, and delete the raw files."""
    folder = (root or raw_root()) / day
    started = time.time()
    stats = json.loads((folder / "stats.json").read_text()) if (folder / "stats.json").exists() else {}
    out: dict[str, dict] = defaultdict(dict)

    # trades -> order flow
    flow: dict[str, dict] = defaultdict(lambda: {"n": 0, "usd": 0.0, "buy_usd": 0.0, "whale_buy": 0.0,
                                                 "whale_sell": 0.0, "whales": 0, "pv": 0.0, "qty": 0.0,
                                                 "minute": {}, "hour_usd": [0.0] * 24, "hi": 0.0, "lo": math.inf,
                                                 "first": None, "last": None})
    for t, pid, side, price, size in _read(folder, "trades"):
        f = flow[pid]
        usd = price * size
        f["n"] += 1
        f["usd"] += usd
        f["pv"] += price * size
        f["qty"] += size
        if side == "buy":
            f["buy_usd"] += usd
        if usd >= WHALE_USD:
            f["whales"] += 1
            f["whale_buy" if side == "buy" else "whale_sell"] += usd
        f["minute"][int(t // 60)] = price
        f["hour_usd"][int(t // 3600) % 24] += usd
        f["hi"], f["lo"] = max(f["hi"], price), min(f["lo"], price)
        if f["first"] is None or t < f["first"][0]:
            f["first"] = (t, price)
        if f["last"] is None or t >= f["last"][0]:
            f["last"] = (t, price)
    for pid, f in flow.items():
        mins = [f["minute"][k] for k in sorted(f["minute"])]
        rets = [math.log(b / a) for a, b in zip(mins, mins[1:]) if a > 0 and b > 0]
        peak = max(range(24), key=lambda h: f["hour_usd"][h])
        out[pid]["market"] = {
            "trades": f["n"], "volume_usd": round(f["usd"]), "taker_buy_share": round(f["buy_usd"] / f["usd"], 3) if f["usd"] else None,
            "net_taker_buy_usd": round(2 * f["buy_usd"] - f["usd"]), "whale_trades": f["whales"],
            "whale_net_buy_usd": round(f["whale_buy"] - f["whale_sell"]), "vwap": f["pv"] / f["qty"] if f["qty"] else None,
            "open": f["first"][1], "close": f["last"][1], "high": f["hi"], "low": f["lo"],
            "change_pct": round((f["last"][1] / f["first"][1] - 1) * 100, 2) if f["first"][1] else None,
            "range_pct": round((f["hi"] / f["lo"] - 1) * 100, 2) if f["lo"] not in (0, math.inf) else None,
            "minute_vol_pct": round(statistics.pstdev(rets) * 100, 3) if len(rets) > 10 else None,
            "busiest_hour_utc": peak, "last_6h_volume_share": round(sum(f["hour_usd"][18:]) / f["usd"], 3) if f["usd"] else None}

    # books -> liquidity
    liq: dict[str, list[dict]] = defaultdict(list)
    for r in _read(folder, "books"):
        liq[r["p"]].append(r)
    for pid, rows in liq.items():
        def avg(k):
            v = [r[k] for r in rows if r.get(k) is not None]
            return round(statistics.fmean(v), 3) if v else None
        last = rows[-1]
        out[pid]["liquidity"] = {"samples": len(rows), "spread_bps": avg("spread_bps"), "bid_1pct_usd": avg("bid_1"),
                                 "ask_1pct_usd": avg("ask_1"), "imbalance_1pct": avg("imbalance_1"),
                                 "imbalance_1pct_last": last.get("imbalance_1"), "top5_only": bool(last.get("top5_only"))}

    # futures
    fut: dict[str, list[dict]] = defaultdict(list)
    for r in _read(folder, "futures"):
        fut[f"{r['b']}-USD"].append(r)
    for pid, rows in fut.items():
        oi = [r["oi_usd"] for r in rows if r.get("oi_usd")]
        fr = [r["funding_8h_pct"] for r in rows if r.get("funding_8h_pct") is not None]
        out[pid]["futures"] = {"oi_start_usd": round(oi[0]) if oi else None, "oi_end_usd": round(oi[-1]) if oi else None,
                               "oi_change_pct": round((oi[-1] / oi[0] - 1) * 100, 1) if len(oi) > 1 and oi[0] else None,
                               "funding_8h_pct_avg": round(statistics.fmean(fr), 4) if fr else None,
                               "funding_8h_pct_last": fr[-1] if fr else None}

    # chatter
    per: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for name in ("bluesky", "reddit", "news"):
        for r in _read(folder, name):
            for t in r.get("c") or []:
                per[f"{t}-USD"][name].append(r)
    for pid, src in per.items():
        bs = src.get("bluesky", [])
        authors = defaultdict(int)
        for r in bs:
            authors[r.get("a")] += 1
        top5 = sum(sorted(authors.values(), reverse=True)[:5])
        hours = [0] * 24
        for r in bs:
            hours[int(r["t"] // 3600) % 24] += 1
        out[pid]["chatter"] = {
            "bluesky_posts": len(bs), "bluesky_accounts": len(authors),
            "top5_accounts_share": round(top5 / len(bs), 3) if bs else None,
            "bluesky_by_hour_utc": hours,
            "reddit_posts": sum(1 for r in src.get("reddit", []) if r.get("k") == "new"),
            "reddit_comments": sum(1 for r in src.get("reddit", []) if r.get("k") == "comments"),
            "news_headlines": len(src.get("news", []))}
        out[pid]["texts"] = {
            "news": [{"s": r["s"], "x": r["x"][:400], "u": r["u"]} for r in sorted(src.get("news", []), key=lambda r: r["t"])][:SAMPLE_NEWS],
            "reddit": [{"k": r["k"], "x": r["x"][:400], "u": r["u"]} for r in _diverse(src.get("reddit", []), SAMPLE_REDDIT)],
            "bluesky": [{"x": r["x"][:300]} for r in _diverse(bs, SAMPLE_BLUESKY)]}

    summary = {"day": day, "coins": len(out), "seconds": round(time.time() - started, 1),
               "bytes_in": sum(s.get("bytes_in", 0) for s in (stats.get("sources") or {}).values()),
               "stored_bytes": stats.get("stored_bytes"), "sources": stats.get("sources") or {}}
    with db.session() as con:
        for pid, data in out.items():
            con.execute("INSERT OR REPLACE INTO daily_coin_data(day, symbol, data_json) VALUES(?,?,?)",
                        (day, pid, json.dumps(data, default=str)))
        con.execute("INSERT OR REPLACE INTO daily_harvest(day, processed_at, stats_json) VALUES(?,?,?)",
                    (day, config.now_iso(), json.dumps(summary)))
    if delete:
        shutil.rmtree(folder, ignore_errors=True)
    log.info("processed %s: %d coins in %.0fs", day, len(out), summary["seconds"])
    return summary


def process_finished_days() -> list[str]:
    """Process (then delete) every raw day folder older than today, oldest first."""
    today = utc_day()
    done = []
    for folder in sorted(p for p in raw_root().glob("????-??-??") if p.is_dir()):
        if folder.name < today:
            process(folder.name)
            done.append(folder.name)
    return done


async def nightly(sink: Sink) -> None:
    while True:
        await asyncio.sleep(60)
        if datetime.now(timezone.utc).hour == 0 and datetime.now(timezone.utc).minute < 5:
            continue   # give late writes for yesterday a few minutes
        sink.flush()
        try:
            await asyncio.to_thread(process_finished_days)
        except Exception:
            log.exception("nightly processing failed")


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    db.init_db()
    coins = Coins(coin_names())
    products = await asyncio.to_thread(coinbase_products, coins.tickers)
    on_cb = {p.removesuffix("-USD") for p in products}
    okx_inst = [f"{t}-USDT" for t in coins.tickers if t not in on_cb]
    log.info("harvesting %d Coinbase products, %d OKX markets, %d coins for chatter", len(products), len(okx_inst),
             len(coins.tickers))
    sink, state = Sink(), {}
    import signal
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):   # systemd stop: finish the gzip files cleanly
        loop.add_signal_handler(sig, lambda: [t.cancel() for t in asyncio.all_tasks(loop) if t is not asyncio.current_task()])
    try:
        await asyncio.gather(_forever("bluesky", firehose, sink, coins, state),
                             _forever("coinbase", coinbase, sink, products),
                             _forever("okx", okx, sink, okx_inst),
                             _forever("pollers", pollers, sink, coins),
                             _forever("nightly", nightly, sink))
    finally:
        sink.flush()
        sink.close()


def latest_stats() -> dict:
    """Today's harvest so far (from the running service's stats file) and the last processed day."""
    today = raw_root() / utc_day() / "stats.json"
    live = json.loads(today.read_text()) if today.exists() else None
    with db.session() as con:
        r = con.execute("SELECT day, stats_json FROM daily_harvest ORDER BY day DESC LIMIT 1").fetchone()
    return {"today": live, "last_day": json.loads(r["stats_json"]) if r else None}


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass   # stopped by systemd; the files were closed in main()
