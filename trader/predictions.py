"""Prediction markets (event contracts) via Kalshi's public API. Manual trading only; the bot never uses them.

Symbol format: "PM:<market ticker>:YES" or ":NO". A contract costs its price (e.g. $0.37) and pays $1.00 if the
event resolves on your side, $0 otherwise.
"""
from __future__ import annotations

import sqlite3
import threading
import time

from . import config, ledger, marketdata
from .rules import Check, Result

API = "https://api.elections.kalshi.com/trade-api/v2"
_cache: dict = {"at": 0.0, "markets": []}
_lock = threading.Lock()
_settle_checked: dict[str, float] = {}


def is_prediction(symbol: str) -> bool:
    return symbol.startswith("PM:")


def make_symbol(ticker: str, side: str) -> str:
    return f"PM:{ticker}:{side.upper()}"


def parse(symbol: str) -> tuple[str, str]:
    _, ticker, side = symbol.split(":")
    return ticker, side


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _row(m: dict) -> dict:
    return {"ticker": m["ticker"], "title": m.get("title", ""), "choice": m.get("yes_sub_title") or "",
            "yes_bid": _f(m.get("yes_bid_dollars")), "yes_ask": _f(m.get("yes_ask_dollars")),
            "no_bid": _f(m.get("no_bid_dollars")), "no_ask": _f(m.get("no_ask_dollars")),
            "volume": _f(m.get("volume_fp")) or 0.0, "volume_24h": _f(m.get("volume_24h_fp")) or 0.0,
            "close_time": m.get("close_time"), "status": m.get("status"), "result": m.get("result") or ""}


def markets(query: str | None = None, limit: int = 40) -> list[dict]:
    """Open markets with live prices, most active first (cached 5 minutes)."""
    with _lock:
        fresh = time.time() - _cache["at"] < 300 and _cache["markets"]
    if not fresh:
        rows, cursor = [], ""
        for _ in range(4):
            d = marketdata.http_json(f"{API}/events?status=open&limit=200&with_nested_markets=true"
                                     + (f"&cursor={cursor}" if cursor else ""), headers=marketdata.UA)
            book = config.rules()["predictions"]
            for e in d.get("events", []):
                if e.get("category") not in book["robinhood_categories"]:
                    continue  # only categories Robinhood's prediction markets offer
                for m in e.get("markets", []):
                    if any(m["ticker"].startswith(x) for x in book["exclude_ticker_prefixes"]):
                        continue
                    r = _row(m)
                    if r["yes_ask"] and r["no_ask"] and 0 < r["yes_ask"] < 1 and 0 < r["no_ask"] < 1:
                        rows.append(r)
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        with _lock:
            _cache.update(at=time.time(), markets=sorted(rows, key=lambda r: (r["volume_24h"], r["volume"]), reverse=True))
    rows = _cache["markets"]
    if query:
        q = query.lower()
        rows = [r for r in rows if q in r["title"].lower() or q in r["choice"].lower()]
    return rows[:limit]


def market(ticker: str) -> dict:
    return _row(marketdata.http_json(f"{API}/markets/{ticker}", headers=marketdata.UA)["market"])


def quote(symbol: str, m: dict | None = None) -> dict:
    ticker, side = parse(symbol)
    m = m or market(ticker)
    s = side.lower()
    return {"symbol": symbol, "price": m[f"{s}_bid"] or 0.0, "bid": m[f"{s}_bid"] or 0.0, "ask": m[f"{s}_ask"],
            "instrument_type": "PREDICTION", "name": f"{m['title']}{' - ' + m['choice'] if m['choice'] else ''} ({side})",
            "status": m["status"], "result": m["result"], "quote_ts": config.now_iso(), "source": "Kalshi"}


def order(con: sqlite3.Connection, exp: dict, plan: dict, symbol: str, action: str, contracts: int | None) -> dict:
    """BUY at the ask or SELL (before resolution) at the bid. Whole contracts; fees per contract per side."""
    fee = config.rules()["predictions"]["fee_per_contract_per_side"]
    q = quote(symbol)
    held = ledger.positions(con, exp["id"]).get(symbol)
    checks = [Check("Paper money only", True, "Simulated event contract; no exchange is contacted."),
              Check("Market open for trading", q["status"] in ("active", "open"), f"Market status: {q['status']}.")]
    n = int(contracts or 0)
    if action == "BUY":
        price = q["ask"] or 0.0
        cost = n * price + n * fee
        cash = ledger.cash_state(con, exp["id"])["settled"]
        checks.append(Check("Price available", 0 < price < 1, f"Ask ${price:.2f} per contract (pays $1.00 if right)."))
        checks.append(Check("Cash available", n >= 1 and cost <= cash + 0.005,
                            f"{n} contract(s) x ${price:.2f} + fees ${n * fee:.2f} = ${cost:,.2f}; ${cash:,.2f} cash."))
    else:
        n = int(n or (held["qty"] if held else 0))
        price = q["bid"] or 0.0
        checks.append(Check("You own these contracts", bool(held) and n <= held["qty"] + 1e-9,
                            f"You hold {held['qty']:.0f}." if held else "You don't own this side."))
    failed = [c for c in checks if not c.passed]
    result = Result("REJECTED" if failed else "APPROVED",
                    ("Blocked: " + "; ".join(c.name for c in failed)) if failed else "Approved", 0.0, float(n), checks)
    cur = con.execute(
        "INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,plan_version_id,"
        "trigger,quote_price,quote_ts,checks_json,order_type) VALUES('',?,?,?,?,?,?,?,?,?,?,'user_order',?,?,?,'market')",
        (config.now_iso(), symbol, action, n, price, round(n * price, 2), result.status, q["name"], exp["id"], plan["id"],
         price, q["quote_ts"], __import__("json").dumps(result.to_dict())))
    oid = cur.lastrowid
    if failed:
        return {"id": oid, "status": "REJECTED", "message": result.message, "rules": result.to_dict()}
    ledger.charge(con, exp["id"], "fee", n * fee, f"Event contract fees ({n})")
    realized = None
    if action == "BUY":
        ledger.apply_buy(con, exp["id"], symbol, round(n * price, 2), price, oid, 0)
    else:
        from . import market_calendar
        realized = ledger.apply_sell(con, exp["id"], symbol, n, price, oid, market_calendar.market_date())["realized_pnl"]
    con.execute("UPDATE orders SET status='FILLED', filled_at=?, realized_pnl=? WHERE id=?", (config.now_iso(), realized, oid))
    ledger.upsert_marks(con, {symbol: q})
    return {"id": oid, "status": "FILLED", "realized_pnl": realized,
            "message": f"FILLED: {'Bought' if action == 'BUY' else 'Sold'} {n} x {q['name']} @ ${price:.2f}"}


def refresh(con: sqlite3.Connection, exp: dict, plan: dict, every_seconds: int = 300) -> list[dict]:
    """Re-mark held contracts and settle any that resolved ($1 or $0 per contract)."""
    out = []
    for sym, p in ledger.positions(con, exp["id"]).items():
        if not is_prediction(sym) or time.time() - _settle_checked.get(sym, 0) < every_seconds:
            continue
        _settle_checked[sym] = time.time()
        try:
            q = quote(sym)
        except Exception:
            continue
        ticker, side = parse(sym)
        if q["result"] in ("yes", "no"):
            payout = 1.0 if q["result"] == side.lower() else 0.0
            cur = con.execute("INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,"
                              "plan_version_id,trigger,order_type) VALUES('',?,?,'SELL',?,?,?,'PENDING',?,?,?,'settlement','market')",
                              (config.now_iso(), sym, p["qty"], payout, p["qty"] * payout,
                               f"Event resolved {q['result'].upper()}: {'you were right' if payout else 'you were wrong'}",
                               exp["id"], plan["id"]))
            from . import market_calendar
            r = ledger.apply_sell(con, exp["id"], sym, p["qty"], payout, cur.lastrowid, market_calendar.market_date())
            con.execute("UPDATE orders SET status='FILLED', filled_at=?, realized_pnl=? WHERE id=?",
                        (config.now_iso(), r["realized_pnl"], cur.lastrowid))
            out.append({"symbol": sym, "result": q["result"], "realized_pnl": r["realized_pnl"]})
        else:
            ledger.upsert_marks(con, {sym: q})
    return out
