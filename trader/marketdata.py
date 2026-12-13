"""No-account market data from Yahoo's public chart endpoint (may be delayed; freshness is always recorded)."""
from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import config

UA = {"User-Agent": "Mozilla/5.0 TheBrainPaperTrader/2.0"}
_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()


def http_json(url: str, *, method: str = "GET", headers: dict | None = None,
              payload: dict | None = None, timeout: int = 25) -> dict:
    body = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.load(response)


def market_metrics(bars: list[dict]) -> dict | None:
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]
    if len(closes) < 21:
        return None
    sma10 = sum(closes[-10:]) / 10
    sma20 = sum(closes[-20:]) / 20
    changes = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 20, len(closes))]
    mean = sum(changes) / len(changes)
    vol = (sum((x - mean) ** 2 for x in changes) / len(changes)) ** 0.5
    volumes = [float(b.get("v") or 0) for b in bars[-26:]]
    return {
        "last_bar_close": closes[-1], "sma10": round(sma10, 4), "sma20": round(sma20, 4),
        "trend": "up" if sma10 > sma20 else "down",
        "return_1bar": round(closes[-1] / closes[-2] - 1, 5),
        "return_20bar": round(closes[-1] / closes[-21] - 1, 5),
        "volatility_20bar": round(vol, 5),
        "avg_volume_per_bar": round(sum(volumes) / max(1, len(volumes))),
        "bar_time": bars[-1]["t"], "bars": len(closes),
    }


def fetch_yahoo(symbol: str) -> dict:
    encoded = urllib.parse.quote(symbol, safe="")
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}"
           f"?range=10d&interval=15m&includePrePost=false")
    raw = http_json(url, headers=UA)
    chart = (raw.get("chart", {}).get("result") or [None])[0]
    if not chart:
        raise RuntimeError(f"No chart data for {symbol}")
    meta = chart.get("meta", {})
    q = (chart.get("indicators", {}).get("quote") or [{}])[0]
    bars = []
    for i, ts in enumerate(chart.get("timestamp") or []):
        c = (q.get("close") or [None])[i] if i < len(q.get("close") or []) else None
        if c is None:
            continue
        bars.append({"t": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
                     "o": (q.get("open") or [None])[i], "h": (q.get("high") or [None])[i],
                     "l": (q.get("low") or [None])[i], "c": c, "v": (q.get("volume") or [None])[i]})
    price = meta.get("regularMarketPrice")
    quote_ts = (datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc).isoformat()
                if meta.get("regularMarketTime") else None)
    return {
        "symbol": symbol, "price": float(price) if price is not None else None, "quote_ts": quote_ts,
        "prev_close": meta.get("previousClose") or meta.get("chartPreviousClose"),
        "day_high": meta.get("regularMarketDayHigh"), "day_low": meta.get("regularMarketDayLow"),
        "instrument_type": meta.get("instrumentType"), "exchange": meta.get("exchangeName"),
        "name": meta.get("shortName") or meta.get("longName") or symbol,
        "source": "Yahoo Finance (no account; may be delayed)",
        "metrics": market_metrics(bars), "bars": bars, "fetched_at": config.now_iso(),
    }


def fetch_quotes(symbols: list[str]) -> tuple[dict[str, dict], dict[str, str]]:
    """Fetch quote + 15-minute bars for each symbol. Failures are reported, never guessed."""
    symbols = sorted({s.upper() for s in symbols if s})
    quotes: dict[str, dict] = {}
    errors: dict[str, str] = {}
    if not symbols:
        return quotes, errors
    from . import crypto  # local import: crypto uses this module's HTTP helper

    def fetch(s: str) -> dict:
        if s.endswith("-USD"):
            try:
                return crypto.quote(s)
            except Exception:
                return fetch_yahoo(s)  # coins outside Robinhood's list still price from Yahoo
        return fetch_yahoo(s)

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {s: pool.submit(fetch, s) for s in symbols}
        for s, fut in futures.items():
            try:
                quotes[s] = fut.result()
            except Exception as exc:
                errors[s] = str(exc)[:300]
    with _cache_lock:
        _cache.update(quotes)
    return quotes, errors


def cached(symbol: str) -> dict | None:
    with _cache_lock:
        return _cache.get(symbol.upper())


def public(q: dict) -> dict:
    """Quote without bars, for storing in snapshots and prompts."""
    return {k: v for k, v in q.items() if k != "bars"}
