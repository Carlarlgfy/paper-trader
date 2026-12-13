"""Crypto market data for Robinhood's coin list: CoinGecko (prices, moves, volume) + Coinbase 15-minute bars.

Symbols are kept as "BTC-USD" inside the app. No account or API key is needed.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from . import config, marketdata

CG = "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd&order=market_cap_desc&per_page=250&page={page}" \
     "&price_change_percentage=1h,24h,7d"
_cache: dict = {"at": 0.0, "coins": {}}
_lock = threading.Lock()
_fetch_lock = threading.Lock()  # single-flight: parallel callers share one refresh
TTL = 120  # seconds; CoinGecko's free tier allows roughly 5-15 calls a minute
STALE_OK = 1800  # if CoinGecko refuses (rate limit), keep using the last good data this long (quote_ts shows its age)


def robinhood_coins() -> list[str]:
    return config.rules()["crypto"]["robinhood_us_coins"]


def market(force: bool = False) -> dict[str, dict]:
    """Ticker -> CoinGecko row for every Robinhood coin (3 requests, cached for 2 minutes). If CoinGecko refuses
    (its free tier rate-limits), the last good data is used for up to 30 minutes rather than losing every coin."""
    with _fetch_lock:
        with _lock:
            if not force and time.time() - _cache["at"] < TTL and _cache["coins"]:
                return _cache["coins"]
        try:
            return _refresh()
        except Exception:
            with _lock:
                if _cache["coins"] and time.time() - _cache["at"] < STALE_OK:
                    return _cache["coins"]
            raise


def _refresh() -> dict[str, dict]:
    rows = []
    for page in (1, 2, 3):
        rows += marketdata.http_json(CG.format(page=page), headers=marketdata.UA) or []
    wanted = set(robinhood_coins())
    best: dict[str, dict] = {}
    for r in rows:
        sym = str(r.get("symbol", "")).upper()
        if sym in wanted and (sym not in best or (r.get("market_cap") or 0) > (best[sym].get("market_cap") or 0)):
            best[sym] = r
    with _lock:
        _cache.update(at=time.time(), coins=best)
    return best


def _coinbase_bars(pair: str) -> list[dict]:
    raw = marketdata.http_json(f"https://api.exchange.coinbase.com/products/{pair}/candles?granularity=900",
                               headers=marketdata.UA)
    # Coinbase rows: [time, low, high, open, close, volume], newest first
    return [{"t": datetime.fromtimestamp(r[0], timezone.utc).isoformat(), "o": r[3], "h": r[2], "l": r[1],
             "c": r[4], "v": r[5]} for r in sorted(raw or [], key=lambda r: r[0])][-400:]


def _coinbase_ticker(base: str) -> dict | None:
    try:
        t = marketdata.http_json(f"https://api.exchange.coinbase.com/products/{base}-USD/ticker", headers=marketdata.UA)
        s = marketdata.http_json(f"https://api.exchange.coinbase.com/products/{base}-USD/stats", headers=marketdata.UA)
    except Exception:
        return None
    price, opened = float(t["price"]), float(s.get("open") or 0)
    return {"current_price": price, "last_updated": t.get("time"), "name": base,
            "price_change_percentage_24h_in_currency": (price / opened - 1) * 100 if opened else None,
            "total_volume": float(s.get("volume") or 0) * price}


def quote(symbol: str, with_bars: bool = True) -> dict:
    """Quote for 'SOL-USD' shaped like marketdata.fetch_yahoo output."""
    base = symbol.upper().removesuffix("-USD")
    try:
        row = market().get(base)
    except Exception:
        row = None
    if (not row or row.get("current_price") is None) and base in robinhood_coins():
        row = _coinbase_ticker(base)                 # CoinGecko unavailable: Coinbase's live price for the same coin
    if not row or row.get("current_price") is None:
        raise RuntimeError(f"{base} is not on Robinhood's coin list or has no price")
    bars = []
    if with_bars:
        try:
            bars = _coinbase_bars(f"{base}-USD")
        except Exception:
            try:
                bars = marketdata.fetch_yahoo(symbol)["bars"]
            except Exception:
                bars = []
    return {
        "symbol": f"{base}-USD", "price": float(row["current_price"]),
        "quote_ts": (row.get("last_updated") or datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00"),
        "prev_close": None, "instrument_type": "CRYPTOCURRENCY", "exchange": "CCC", "name": row.get("name") or base,
        "source": "CoinGecko (prices) + Coinbase (15-minute bars)",
        "change_1h_pct": row.get("price_change_percentage_1h_in_currency"),
        "change_24h_pct": row.get("price_change_percentage_24h_in_currency"),
        "change_7d_pct": row.get("price_change_percentage_7d_in_currency"),
        "volume_24h": row.get("total_volume"), "market_cap": row.get("market_cap"),
        "metrics": marketdata.market_metrics(bars) if bars else None, "bars": bars, "fetched_at": config.now_iso(),
    }
