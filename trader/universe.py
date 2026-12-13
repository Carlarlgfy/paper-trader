"""Market-wide movers scan: every US stock (Nasdaq screener, 1 request) + every Robinhood coin (CoinGecko).

Deterministic funnel: tradability filters -> mover score -> slots by focus -> shortlist for the models.
The models never see thousands of symbols, only the ~10 best candidates with why each was picked.
"""
from __future__ import annotations

import math
import threading
import time

from . import config, crypto, crypto_report, marketdata

NASDAQ = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&offset=0&download=true"
EXCLUDE_WORDS = ("warrant", "unit", " right", "rights", "preferred", "depositary share", "notes due", "subordinate")
_stock_cache: dict = {"at": 0.0, "rows": []}
_lock = threading.Lock()
STOCK_TTL = 600


def _num(v) -> float | None:
    try:
        return float(str(v).replace("$", "").replace(",", "").replace("%", ""))
    except (TypeError, ValueError):
        return None


def stock_snapshot() -> list[dict]:
    """All US-listed stocks with price, day % change, volume and market cap (cached 10 minutes)."""
    with _lock:
        if time.time() - _stock_cache["at"] < STOCK_TTL and _stock_cache["rows"]:
            return _stock_cache["rows"]
    raw = marketdata.http_json(NASDAQ, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    rows = []
    for r in ((raw or {}).get("data") or {}).get("rows") or []:
        name = str(r.get("name", ""))
        sym = str(r.get("symbol", "")).strip().upper()
        if not sym or any(ch in sym for ch in "^/ ") or any(w in name.lower() for w in EXCLUDE_WORDS):
            continue
        price, pct, vol, cap = _num(r.get("lastsale")), _num(r.get("pctchange")), _num(r.get("volume")), _num(r.get("marketCap"))
        if price is None or pct is None or vol is None:
            continue
        rows.append({"symbol": sym, "name": name, "price": price, "change_pct": pct, "volume": vol,
                     "dollar_volume": price * vol, "market_cap": cap or 0.0, "sector": r.get("sector") or ""})
    with _lock:
        _stock_cache.update(at=time.time(), rows=rows)
    return rows


def _liquidity(dollar_volume: float) -> float:
    return math.log10(max(dollar_volume, 1.0))


def scan(focus: str = "crypto", market_open: bool = True, options_allowed: bool = False) -> dict:
    """Rank the whole market and return candidate lists with the reason each was picked."""
    sc = config.rules()["scanner"]
    out = {"crypto": [], "stock_up": [], "stock_down": [], "errors": [], "universe": {}}
    try:
        coins = crypto.market()
        skip = set(config.rules()["crypto"]["stablecoins_excluded_from_scan"])
        cands = []
        for sym, r in coins.items():
            vol, cap = r.get("total_volume") or 0, r.get("market_cap") or 0
            h1, h24, d7 = (r.get(k) or 0.0 for k in ("price_change_percentage_1h_in_currency",
                                                      "price_change_percentage_24h_in_currency",
                                                      "price_change_percentage_7d_in_currency"))
            if sym in skip or vol < sc["crypto_min_volume"] or cap < sc["crypto_min_market_cap"]:
                continue
            # Momentum with liquidity: today's move, the last hour's direction, and the weekly trend.
            score = (h24 + 2 * h1 + 0.25 * d7) * (_liquidity(vol) / 9)
            cands.append({"symbol": f"{sym}-USD", "score": round(score, 2), "why": (
                f"24h {h24:+.1f}%, 1h {h1:+.1f}%, 7d {d7:+.1f}%, volume ${vol / 1e6:,.0f}M, "
                f"market cap ${cap / 1e9:,.1f}B")})
        out["universe"]["crypto"] = len(coins)
        # Coins with a measured BUY setup in the recent all-coin Crypto Report come first (best EV first), then
        # the rest by mover score, so the AI's seats go to real setups and not just to whatever moved most.
        recs = crypto_report.recommendations()
        for c in cands:
            r = recs.get(c["symbol"])
            if r and r["action"] in ("BUY", "SHORT"):
                c["why"] += f"; Crypto Report: {r['action']} setup" + (f", EV {r['ev_pct']:+.2f}%" if r.get("ev_pct") is not None else "")
        out["crypto"] = sorted(cands, key=lambda c: (recs.get(c["symbol"], {}).get("action") == "BUY",
                                                     recs.get(c["symbol"], {}).get("ev_pct") or 0, c["score"]), reverse=True)
    except Exception as exc:
        out["errors"].append(f"crypto scan: {exc}")
    if focus != "crypto_only":
        try:
            rows = stock_snapshot()
            eligible = [r for r in rows if r["price"] > sc["stock_min_price"] and r["market_cap"] >= sc["stock_min_market_cap"]
                        and r["dollar_volume"] >= sc["stock_min_dollar_volume"]]
            out["universe"]["stocks"] = len(rows)
            out["universe"]["stocks_tradable_liquid"] = len(eligible)

            def pick(r: dict) -> dict:
                return {"symbol": r["symbol"], "score": round(r["change_pct"] * _liquidity(r["dollar_volume"]) / 9, 2),
                        "why": f"day {r['change_pct']:+.1f}%, ${r['dollar_volume'] / 1e6:,.0f}M traded, "
                               f"market cap ${r['market_cap'] / 1e9:,.1f}B{', ' + r['sector'] if r['sector'] else ''}"}
            ranked = sorted((pick(r) for r in eligible), key=lambda c: c["score"], reverse=True)
            out["stock_up"] = ranked[:25]
            out["stock_down"] = list(reversed(ranked[-25:])) if options_allowed else []
        except Exception as exc:
            out["errors"].append(f"stock scan: {exc}")
    return out


_rotation = {"i": 0}  # round-robin pointer so every coin gets an AI deep-dive over successive cycles


def shortlist(focus: str, market_open: bool, options_allowed: bool, held: list[str], favorites: list[str],
              limit: int = 10, held_values: dict[str, float] | None = None, rotation_slots: int = 2,
              extra: dict[str, str] | None = None) -> tuple[list[str], dict]:
    """Priority order: holdings (largest first) -> favorites -> `extra` picks -> top movers per slot for the focus ->
    a rotating slice of the remaining coins, so all of Robinhood's crypto is reviewed over a few cycles.
    When the stock market is closed only crypto can trade, so only coins are added."""
    slots = dict(config.rules()["scanner"]["slots"].get(focus, config.rules()["scanner"]["slots"]["crypto"]))
    result = scan(focus, market_open, options_allowed)
    if not market_open:
        slots = {"crypto": slots["crypto"] + slots["stock_up"] + slots["stock_down"], "stock_up": 0, "stock_down": 0}
    picked: list[str] = []
    why: dict[str, str] = {}
    for s in sorted(held, key=lambda x: -(held_values or {}).get(x, 0)):
        picked.append(s)
        why[s] = "you hold it"
    for s in favorites:
        if s not in picked and (market_open or s.endswith("-USD")):
            picked.append(s)
            why[s] = "on your favorites list"
    for s, reason in (extra or {}).items():   # e.g. coins whose chatter the Buzz read rates as early, not late
        if s not in picked:
            picked.append(s)
            why[s] = reason
    for kind in ("crypto", "stock_up", "stock_down"):
        n = 0
        for c in result[kind]:
            if n >= slots.get(kind, 0) or len(picked) >= limit + len(held):
                break
            if c["symbol"] in picked:
                continue
            picked.append(c["symbol"])
            label = {"crypto": "top crypto mover", "stock_up": "top stock gainer",
                     "stock_down": "big stock decliner (put candidate)"}[kind]
            why[c["symbol"]] = f"{label}: {c['why']}"
            n += 1
    rest = [c for c in result["crypto"] if c["symbol"] not in picked]
    if focus != "stocks" and rest and rotation_slots:
        start = _rotation["i"] % len(rest)
        for c in (rest[start:] + rest[:start])[:rotation_slots]:
            picked.append(c["symbol"])
            why[c["symbol"]] = f"rotating coin review (every coin gets a turn): {c['why']}"
        _rotation["i"] = start + rotation_slots
    return picked, {"why": why, "universe": result["universe"], "errors": result["errors"],
                    "top_crypto": result["crypto"][:10], "top_stock_gainers": result["stock_up"][:10]}
