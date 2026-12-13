"""Simulated equity options: long calls and puts (Robinhood options Level 2).

No free options-chain feed is available without credentials, so prices come from the
Black-Scholes model using the underlying's live price and its own recent volatility,
plus a bid/ask spread. They are labeled "model prices" everywhere. What this teaches is
real: premium x 100 per contract, whole contracts only, time decay, and expiration.
"""
from __future__ import annotations

import math
import sqlite3
import threading
from datetime import date, datetime, timedelta

from . import config, market_calendar, marketdata

MULTIPLIER = 100
_vol_cache: dict[tuple[str, str], float] = {}
_vol_lock = threading.Lock()


# ------------------------------------------------------------------ contract symbols
def make_symbol(underlying: str, right: str, strike: float, expiry: date) -> str:
    return f"{underlying} {expiry.isoformat()} {right} {strike:g}"


def is_option(symbol: str) -> bool:
    return " " in symbol


def parse(symbol: str) -> dict:
    und, exp, right, strike = symbol.split(" ")
    return {"underlying": und, "expiry": date.fromisoformat(exp), "right": right, "strike": float(strike)}


def describe(symbol: str) -> str:
    p = parse(symbol)
    kind = "call" if p["right"] == "C" else "put"
    style = " (index, cash-settled)" if index_spec(p["underlying"]) else ""
    return f"{p['underlying']} ${p['strike']:g} {kind} expiring {p['expiry'].strftime('%b %d')}{style}"


def index_spec(underlying: str) -> dict | None:
    return config.rules()["options"]["index_underlyings"].get(underlying.upper())


def data_symbol(underlying: str) -> str:
    """Symbol to fetch a price for: ^GSPC for SPX/XSP etc., the ticker itself for stocks/ETFs."""
    spec = index_spec(underlying)
    return spec["data"] if spec else underlying


def spot(underlying: str, quote: dict | None) -> float | None:
    if not quote or quote.get("price") is None:
        return None
    spec = index_spec(underlying)
    return float(quote["price"]) * (spec["scale"] if spec else 1.0)


def optionable(underlying: str, quote: dict | None) -> bool:
    return bool(quote) and (index_spec(underlying) is not None or quote.get("instrument_type") in ("EQUITY", "ETF"))


def fee_per_contract(symbol: str) -> float:
    o = config.rules()["options"]
    return o["regulatory_fee_per_contract"] + (o["index_fee_per_contract"] if index_spec(parse(symbol)["underlying"]) else 0)


def strike_step(spot: float, underlying: str | None = None) -> float:
    spec = index_spec(underlying) if underlying else None
    if spec:
        return float(spec["strike_step"])
    return 0.5 if spot < 25 else 1.0 if spot < 100 else 2.5 if spot < 250 else 5.0


def pick_expiry(today: date, days: int = 30) -> date:
    """The Friday about `days` out (Thursday if that Friday is a holiday), like a standard monthly-ish contract."""
    target = today + timedelta(days=days)
    after = target + timedelta(days=(4 - target.weekday()) % 7)
    before = after - timedelta(days=7)
    d = before if (target - before) < (after - target) and (before - today).days >= 7 else after
    while not market_calendar.is_trading_day(d):
        d -= timedelta(days=1)
    return d


def choose_contract(underlying: str, right: str, spot: float, today: date | None = None) -> str:
    """At-the-money contract about a month out. The model chooses direction; code chooses the contract."""
    today = today or market_calendar.market_date()
    step = strike_step(spot, underlying)
    strike = round(round(spot / step) * step, 2)
    return make_symbol(underlying, right, strike, pick_expiry(today))


# ------------------------------------------------------------------ pricing
def _ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def black_scholes(spot: float, strike: float, years: float, vol: float, rate: float, right: str) -> dict:
    if years <= 0 or vol <= 0:
        intrinsic = max(0.0, spot - strike) if right == "C" else max(0.0, strike - spot)
        return {"price": intrinsic, "delta": (1.0 if intrinsic > 0 else 0.0) * (1 if right == "C" else -1), "theta_day": 0.0}
    sq = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + vol * vol / 2) * years) / sq
    d2 = d1 - sq
    pdf = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi)
    if right == "C":
        price = spot * _ncdf(d1) - strike * math.exp(-rate * years) * _ncdf(d2)
        delta = _ncdf(d1)
        theta = -spot * pdf * vol / (2 * math.sqrt(years)) - rate * strike * math.exp(-rate * years) * _ncdf(d2)
    else:
        price = strike * math.exp(-rate * years) * _ncdf(-d2) - spot * _ncdf(-d1)
        delta = _ncdf(d1) - 1
        theta = -spot * pdf * vol / (2 * math.sqrt(years)) + rate * strike * math.exp(-rate * years) * _ncdf(-d2)
    return {"price": max(price, 0.0), "delta": delta, "theta_day": theta / 365}


def volatility(underlying: str) -> float:
    """Annualized volatility from ~3 months of daily closes (+10% as a typical implied-vol premium)."""
    key = (underlying, market_calendar.market_date().isoformat())
    with _vol_lock:
        if key in _vol_cache:
            return _vol_cache[key]
    vol = 0.35
    try:
        raw = marketdata.http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{data_symbol(underlying)}?range=3mo&interval=1d",
                                   headers=marketdata.UA)
        closes = [c for c in raw["chart"]["result"][0]["indicators"]["quote"][0]["close"] if c]
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        if len(rets) > 20:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(252) * 1.10
    except Exception:
        pass
    vol = min(max(vol, 0.12), 2.5)
    with _vol_lock:
        _vol_cache[key] = vol
    return vol


def quote(symbol: str, spot: float, now: datetime | None = None, vol: float | None = None, rate: float = 0.04) -> dict:
    """Model bid/mid/ask per share for a contract, plus Greeks. Multiply by 100 for one contract."""
    now = now or config.now_utc()
    p = parse(symbol)
    close = market_calendar.session(p["expiry"])
    expiry_dt = close[1] if close else datetime.combine(p["expiry"], datetime.min.time(), config.ET)
    years = max((expiry_dt - now).total_seconds(), 0) / (365 * 86400)
    vol = vol if vol is not None else volatility(p["underlying"])
    bs = black_scholes(spot, p["strike"], years, vol, rate, p["right"])
    mid = bs["price"]
    half = max(0.02, mid * 0.03)  # simulated half-spread
    bid, ask = max(0.0, round(mid - half, 2)), round(mid + half, 2) if mid > 0 else 0.0
    return {"symbol": symbol, "underlying": p["underlying"], "right": p["right"], "strike": p["strike"],
            "expiry": p["expiry"].isoformat(), "days_to_expiry": (p["expiry"] - market_calendar.market_date(now)).days,
            "spot": spot, "vol": round(vol, 4), "mid": round(mid, 4), "bid": bid, "ask": ask,
            "delta": round(bs["delta"], 3), "theta_day": round(bs["theta_day"], 4),
            "contract_cost": round(ask * MULTIPLIER, 2), "source": "Model price (Black-Scholes, simulated)",
            "quote_ts": now.isoformat()}


def mark_positions(con: sqlite3.Connection, symbols: list[str], underlying_quotes: dict[str, dict]) -> dict[str, dict]:
    """Update marks for held option contracts (value per contract = mid x 100)."""
    out = {}
    for sym in symbols:
        und = parse(sym)["underlying"]
        sp = spot(und, underlying_quotes.get(data_symbol(und)))
        if sp is None:
            continue
        q = quote(sym, sp)
        out[sym] = q
        con.execute(
            "INSERT INTO marks(symbol,price,ts,source,instrument_type,exchange,name,fetched_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(symbol) DO UPDATE SET price=excluded.price, ts=excluded.ts, source=excluded.source, "
            "instrument_type=excluded.instrument_type, name=excluded.name, fetched_at=excluded.fetched_at",
            (sym, q["mid"] * MULTIPLIER, q["quote_ts"], q["source"], "OPTION", "OPRA (simulated)", describe(sym),
             config.now_iso()),
        )
    return out
