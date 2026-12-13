"""Hyperliquid market data: Hyperliquid's free public /info API for live prices, 0xArchive for batched history.

0xArchive's free plan gives 50,000 credits a month and only the last 30 days, so it is for history pulls, never
polling. Every response's credit headers are saved, and calls stop before the monthly budget runs out
(`oxarchive_reserve_credits`). Candle history falls back to Hyperliquid's own candleSnapshot when there is no key
or no budget.

The key comes from the OXARCHIVE_API_KEY environment variable or `oxarchive_api_key` in secrets.json (which must
not be readable by other users). It is only ever sent in the X-API-Key header: never logged, stored elsewhere or
returned. Read-only market data; nothing here can sign or place an order.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from . import config

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
ARCHIVE_URL = "https://api.0xarchive.io/v1"
UA = "TheBrainPaperTrader/2.0"
ARCHIVE_MIN_GAP = 0.1          # seconds between 0xArchive calls (free plan allows 15 a second)
ARCHIVE_PAGE_LIMIT = 10_000    # rows per page, the API's maximum
ARCHIVE_INTERVALS = {"1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"}
HL_INTERVALS = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "8h", "12h", "1d", "3d", "1w", "1M"}
MAX_RETRY_WAIT = 10            # seconds; a longer wait means give up for now

_archive_lock = threading.Lock()
_last_archive_call = 0.0


class ArchiveError(RuntimeError):
    """A 0xArchive call that failed or was refused locally. `code` is the API's error_code or a local reason."""

    def __init__(self, code: str, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(f"0xArchive {code}: {message}")
        self.code, self.status, self.retry_after = code, status, retry_after


def _open(req: urllib.request.Request, timeout: int):
    """Single network entry point so tests can replace it."""
    return urllib.request.urlopen(req, timeout=timeout)


# ---------------------------------------------------------------- Hyperliquid public /info (no account, no key)

def info(payload: dict, timeout: int = 20):
    req = urllib.request.Request(HL_INFO_URL, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    with _open(req, timeout) as response:
        return json.load(response)


def mids() -> dict[str, float]:
    """Mid price of every Hyperliquid perp, keyed by coin ("BTC"). Spot ("@1", "PURR/USDC") and outcome ("#1")
    markets are dropped. Delisted perps keep a stale last price here, so use perp_contexts() for listed ones."""
    return {coin: float(px) for coin, px in info({"type": "allMids"}).items()
            if coin[0] not in "@#" and "/" not in coin}


def book(coin: str) -> dict:
    """Top of book plus up to 20 levels a side."""
    raw = info({"type": "l2Book", "coin": coin})
    bids, asks = ([{"px": float(l["px"]), "sz": float(l["sz"]), "n": l["n"]} for l in side] for side in raw["levels"])
    bid, ask = (bids[0]["px"] if bids else None), (asks[0]["px"] if asks else None)
    mid = (bid + ask) / 2 if bid and ask else None
    return {"coin": coin, "bid": bid, "ask": ask, "mid": mid,
            "spread_bps": round((ask - bid) / mid * 1e4, 2) if mid else None,
            "bids": bids, "asks": asks, "ts": _iso(raw.get("time")),
            "source": "Hyperliquid public API (no account)"}


def perp_contexts() -> dict[str, dict]:
    """Per-perp mark, oracle, hourly funding, open interest, 24h volume, max leverage and size decimals."""
    meta, ctxs = info({"type": "metaAndAssetCtxs"})
    out = {}
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset.get("isDelisted"):
            continue
        out[asset["name"]] = {
            "mark": _num(ctx.get("markPx")), "oracle": _num(ctx.get("oraclePx")), "mid": _num(ctx.get("midPx")),
            "funding_hourly": _num(ctx.get("funding")), "open_interest": _num(ctx.get("openInterest")),
            "day_volume_usd": _num(ctx.get("dayNtlVlm")), "prev_day_px": _num(ctx.get("prevDayPx")),
            "max_leverage": asset.get("maxLeverage"), "sz_decimals": asset.get("szDecimals"),
        }
    return out


def hl_candles(coin: str, interval: str, start_ms: int, end_ms: int | None = None) -> list[dict]:
    """Hyperliquid's own candles (only the most recent 5,000 per interval), as {"t","o","h","l","c","v"} bars."""
    if interval not in HL_INTERVALS:
        raise ValueError(f"Hyperliquid has no {interval} candles")
    req = {"coin": coin, "interval": interval, "startTime": int(start_ms), "endTime": int(end_ms or _now_ms())}
    rows = info({"type": "candleSnapshot", "req": req})
    return [{"t": _iso(r["t"]), "o": float(r["o"]), "h": float(r["h"]), "l": float(r["l"]),
             "c": float(r["c"]), "v": float(r["v"]), "trades": r.get("n")} for r in rows]


def hl_funding(coin: str, start_ms: int, end_ms: int | None = None) -> list[dict]:
    """Hourly funding rates (positive: longs pay shorts)."""
    payload = {"type": "fundingHistory", "coin": coin, "startTime": int(start_ms)}
    if end_ms:
        payload["endTime"] = int(end_ms)
    return [{"t": _iso(r["time"]), "rate": float(r["fundingRate"]), "premium": float(r["premium"])}
            for r in info(payload)]


# ---------------------------------------------------------------- 0xArchive (free key, credit budget)

def archive_key() -> str | None:
    key = os.environ.get("OXARCHIVE_API_KEY", "").strip()
    if key:
        return key
    path = config.secrets_path()
    key = (config.secrets().get("oxarchive_api_key") or "").strip()
    if key and path.stat().st_mode & 0o077:
        raise ArchiveError("insecure_key_file", f"{path.name} can be read by other users; run chmod 600 on it")
    return key or None


def key_status() -> str:
    """Where the key would come from, without revealing it."""
    if os.environ.get("OXARCHIVE_API_KEY", "").strip():
        return "set (environment)"
    try:
        return "set (secrets.json)" if archive_key() else "missing"
    except ArchiveError as exc:
        return f"refused ({exc.code})"


def _usage_path():
    return config.data_dir() / "oxarchive_usage.json"


def usage() -> dict:
    """Last known monthly credits, from the headers of the most recent 0xArchive response."""
    return config.read_json(_usage_path(), {})


def _record_usage(headers) -> None:
    fields = {"limit": "x-credits-limit", "used": "x-credits-used", "remaining": "x-credits-remaining",
              "reset": "x-credits-reset"}
    found = {k: int(float(headers[h])) for k, h in fields.items() if headers.get(h) not in (None, "")}
    if found:
        config.write_json(_usage_path(), {**usage(), **found, "updated": config.now_iso()})


def reserve_credits() -> int:
    return int(config.cfg().get("oxarchive_reserve_credits", 2000))


def budget_ok() -> bool:
    u = usage()
    if u.get("reset") and u["reset"] <= config.now_utc().timestamp():
        return True                      # the month rolled over since we last looked
    return u.get("remaining") is None or u["remaining"] > reserve_credits()


def archive(path: str, params: dict | None = None, timeout: int = 30) -> tuple[object, dict]:
    """GET one 0xArchive route (path after /v1). Returns (data, meta). Retries once on a short rate-limit wait."""
    global _last_archive_call
    key = archive_key()
    if not key:
        raise ArchiveError("no_key", "no API key yet (set OXARCHIVE_API_KEY or oxarchive_api_key in secrets.json)")
    if not budget_ok():
        raise ArchiveError("budget", f"stopped with {usage().get('remaining')} credits left "
                                     f"(reserve {reserve_credits()}); resets {_iso_s(usage().get('reset'))}")
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
    url = f"{ARCHIVE_URL}/{path.lstrip('/')}" + (f"?{query}" if query else "")
    req = urllib.request.Request(url, headers={"X-API-Key": key, "User-Agent": UA, "Accept": "application/json"})
    for attempt in (1, 2):
        with _archive_lock:
            wait = _last_archive_call + ARCHIVE_MIN_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_archive_call = time.monotonic()
        try:
            with _open(req, timeout) as response:
                _record_usage(response.headers)
                body = json.load(response)
            return body.get("data"), body.get("meta") or {}
        except urllib.error.HTTPError as exc:
            _record_usage(exc.headers or {})
            err = _archive_error(exc)
            if err.code == "insufficient_credits":
                config.write_json(_usage_path(), {**usage(), "remaining": 0, "updated": config.now_iso()})
            retryable = exc.code in (429, 503) and err.code != "insufficient_credits"
            if attempt == 1 and retryable and (err.retry_after or 1) <= MAX_RETRY_WAIT:
                time.sleep(err.retry_after or 1)
                continue
            raise err from None
    raise AssertionError("unreachable")


def _archive_error(exc: urllib.error.HTTPError) -> ArchiveError:
    try:
        body = json.loads(exc.read() or b"{}")
    except (ValueError, OSError):
        body = {}
    retry = body.get("retry_after") or (exc.headers or {}).get("Retry-After")
    code = body.get("error_code") or ("unauthorized" if exc.code == 401 else f"http_{exc.code}")
    message = str(body.get("error") or exc.reason)[:200]
    if body.get("request_id"):
        message += f" (request_id {body['request_id']})"
    return ArchiveError(code, message, status=exc.code, retry_after=float(retry) if retry else None)


def archive_history(dataset: str, symbol: str, start_ms: int, end_ms: int | None = None,
                    max_pages: int = 20, **params) -> list[dict]:
    """Rows of a time-window route (candles, trades, funding, openinterest, liquidations), following next_cursor.

    The free plan only reaches 30 days back. max_pages caps how many credits one pull can spend."""
    rows: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        data, meta = archive(f"hyperliquid/{dataset}/{symbol}",
                             {"start": int(start_ms), "end": int(end_ms or _now_ms()),
                              "limit": ARCHIVE_PAGE_LIMIT, "cursor": cursor, **params})
        rows.extend(data or [])
        cursor = meta.get("next_cursor")
        if not cursor:
            break
    return rows


def archive_book(coin: str, depth: int = 20) -> dict:
    data, _ = archive(f"hyperliquid/orderbook/{coin}", {"depth": depth})
    return data


def candles(coin: str, interval: str, start_ms: int, end_ms: int | None = None) -> dict:
    """Candle history from 0xArchive when a key and budget allow, otherwise from Hyperliquid. Says which it used."""
    if interval in ARCHIVE_INTERVALS:
        try:
            rows = archive_history("candles", coin, start_ms, end_ms, interval=interval)
            bars = [{"t": r["timestamp"], "o": r["open"], "h": r["high"], "l": r["low"], "c": r["close"],
                     "v": r["volume"], "trades": r.get("trade_count")} for r in rows]
            return {"coin": coin, "interval": interval, "bars": bars, "source": "0xArchive"}
        except ArchiveError as exc:
            if exc.code not in ("no_key", "budget", "insufficient_credits"):
                raise
            fallback = exc.code
    else:
        fallback = "interval"
    return {"coin": coin, "interval": interval, "bars": hl_candles(coin, interval, start_ms, end_ms),
            "source": "Hyperliquid public API", "fallback": fallback}


# ---------------------------------------------------------------- helpers

def _now_ms() -> int:
    return int(config.now_utc().timestamp() * 1000)


def _iso(ms) -> str | None:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat() if ms else None


def _iso_s(seconds) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat() if seconds else "unknown"


def _num(value) -> float | None:
    return float(value) if value not in (None, "") else None
