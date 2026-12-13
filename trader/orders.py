"""Resting orders (limit, stop, stop-limit, trailing stop; good-for-day or good-till-canceled) and recurring buys.

Checked every minute by the scheduler (stocks in market hours, crypto around the clock). When an order triggers,
it is filled in place through the same rules engine and paper broker as every other order.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from . import assets, config, engine, market_calendar, rules

TYPES = ("market", "limit", "stop", "stop_limit", "trailing_stop")
FREQUENCIES = {"daily": 1, "weekly": 7, "biweekly": 14, "monthly": 30}


def submit(con: sqlite3.Connection, exp: dict, plan: dict, order: dict, quote: dict | None) -> dict:
    """Validate and place a user order. Market orders execute now; others rest until triggered."""
    side = str(order.get("side", "")).upper()
    otype = order.get("order_type") or "market"
    symbol = str(order.get("symbol", "")).upper()
    if side not in ("BUY", "SELL", "SHORT", "COVER") or otype not in TYPES or not symbol:
        raise ValueError("Choose buy, sell, short or cover, an order type and a symbol")
    if side in ("SHORT", "COVER") and otype != "market":
        raise ValueError("Short and cover orders are market orders in this simulator")
    amount = float(order.get("amount") or 0) or None
    qty = float(order.get("qty") or 0) or None
    lim, stp, trail = (float(order.get(k) or 0) or None for k in ("limit_price", "stop_price", "trail_pct"))
    if side == "BUY" and not (amount or qty):
        raise ValueError("Enter a dollar amount or a number of shares/coins")
    if otype in ("limit", "stop_limit") and not lim:
        raise ValueError("A limit order needs a limit price")
    if otype in ("stop", "stop_limit") and not stp:
        raise ValueError("A stop order needs a stop price")
    if otype == "trailing_stop" and not (trail and 0 < trail < 50):
        raise ValueError("A trailing stop needs a trail percent between 0 and 50")
    if otype == "trailing_stop" and side != "SELL":
        raise ValueError("Trailing stops are sell orders (they protect a position you own)")
    held = engine.ledger.positions(con, exp["id"]).get(symbol)
    if side == "SELL" and not (held and held["qty"] > 0):
        raise ValueError(f"You don't own {symbol}. To bet on a drop, use Short (margin accounts only).")
    if side == "SHORT" and not (amount or qty):
        raise ValueError("Enter a dollar amount or a number of shares to short")
    intent = rules.Intent(side, symbol, "user_order", amount=amount, qty=qty)
    if otype == "market":
        return engine.place(con, exp, plan, intent, quote, reason=order.get("note") or "Your market order")
    tif = order.get("time_in_force") or "gfd"
    today = market_calendar.market_date()
    crypto = assets.is_crypto(symbol)
    expires = None
    if tif == "gfd":
        expires = today if crypto or market_calendar.is_trading_day(today) and market_calendar.is_open() \
            else market_calendar.next_trading_day(today) if not market_calendar.is_trading_day(today) or \
            config.now_utc() >= market_calendar.session(today)[1] else today
    price = float((quote or {}).get("price") or 0)
    cur = con.execute(
        "INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,plan_version_id,"
        "trigger,quote_price,quote_ts,order_type,limit_price,stop_price,trail_pct,time_in_force,expires_on,peak_price,"
        "requested_amount,requested_qty) VALUES('',?,?,?,?,?,?,'OPEN',?,?,?,'user_order',?,?,?,?,?,?,?,?,?,?,?)",
        (config.now_iso(), symbol, side, qty or 0, lim or stp or price, amount or 0, describe(otype, side, lim, stp, trail),
         exp["id"], plan["id"], price or None, (quote or {}).get("quote_ts"), otype, lim, stp, trail, tif,
         expires.isoformat() if expires else None, price or None, amount, qty))
    return {"id": cur.lastrowid, "status": "OPEN", "message": f"{describe(otype, side, lim, stp, trail)} placed "
            f"({'good for day' if tif == 'gfd' else 'good till canceled'})"}


def _usd(x: float) -> str:
    return f"${x:,.2f}" if x >= 1 else f"${x:.6g}"


def describe(otype: str, side: str, lim, stp, trail) -> str:
    s = side.lower()
    if otype == "limit":
        return f"Limit {s} at {_usd(lim)}"
    if otype == "stop":
        return f"Stop {s} at {_usd(stp)}"
    if otype == "stop_limit":
        return f"Stop-limit {s}: stop {_usd(stp)}, limit {_usd(lim)}"
    if otype == "trailing_stop":
        return f"Trailing stop sell {trail:g}% below the peak"
    return f"Market {s}"


def cancel(con: sqlite3.Connection, exp_id: int, order_id: int) -> None:
    n = con.execute("UPDATE orders SET status='CANCELLED', reason=reason || ' (canceled by you)' "
                    "WHERE id=? AND experiment_id=? AND status='OPEN'", (order_id, exp_id)).rowcount
    if not n:
        raise ValueError("That order isn't open anymore")


def _triggered(o: dict, price: float, bid: float, ask: float) -> tuple[bool, str | None]:
    """Returns (fire_now, convert_to) for one resting order at the current price."""
    t, side = o["order_type"], o["side"]
    if t == "limit":
        return (ask <= o["limit_price"]) if side == "BUY" else (bid >= o["limit_price"]), None
    if t == "stop":
        return (price >= o["stop_price"]) if side == "BUY" else (price <= o["stop_price"]), None
    if t == "stop_limit":
        hit = (price >= o["stop_price"]) if side == "BUY" else (price <= o["stop_price"])
        return False, ("limit" if hit else None)
    if t == "trailing_stop":
        return price <= (o["peak_price"] or price) * (1 - o["trail_pct"] / 100), None
    return False, None


def process(con: sqlite3.Connection, exp: dict, plan: dict, quotes: dict, market_open: bool) -> list[dict]:
    out = []
    today = market_calendar.market_date()
    book = config.rules()
    for o in [dict(r) for r in con.execute("SELECT * FROM orders WHERE experiment_id=? AND status='OPEN' ORDER BY id",
                                           (exp["id"],))]:
        crypto = assets.is_crypto(o["symbol"])
        if o["expires_on"] and (date.fromisoformat(o["expires_on"]) < today or (
                date.fromisoformat(o["expires_on"]) == today and not crypto and not market_open
                and market_calendar.session(today) and config.now_utc() >= market_calendar.session(today)[1])):
            con.execute("UPDATE orders SET status='EXPIRED', reason=reason || ' (expired: good for day)' WHERE id=?", (o["id"],))
            out.append({"id": o["id"], "status": "EXPIRED"})
            continue
        q = quotes.get(o["symbol"])
        if not q or q.get("price") is None or (not crypto and not market_open):
            continue
        price = float(q["price"])
        ask, _ = rules.fill_price(price, "BUY", q.get("instrument_type"), book)
        bid, _ = rules.fill_price(price, "SELL", q.get("instrument_type"), book)
        if o["order_type"] == "trailing_stop" and price > (o["peak_price"] or 0):
            con.execute("UPDATE orders SET peak_price=? WHERE id=?", (price, o["id"]))
            o["peak_price"] = price
        fire, convert = _triggered(o, price, bid, ask)
        if convert:
            con.execute("UPDATE orders SET order_type=?, triggered_at=?, reason=reason || ' (stop hit; now a limit order)' "
                        "WHERE id=?", (convert, config.now_iso(), o["id"]))
            o["order_type"] = convert
            fire, _ = _triggered(o, price, bid, ask)
        if fire:
            intent = rules.Intent(o["side"], o["symbol"], "user_order", amount=o["requested_amount"],
                                  qty=o["requested_qty"])
            res = engine.place(con, exp, plan, intent, q, order_id=o["id"])
            out.append({"id": o["id"], **{k: res.get(k) for k in ("status", "message")}})
    return out


# ------------------------------------------------------------------ recurring investments
def add_recurring(con: sqlite3.Connection, exp_id: int, symbol: str, amount: float, frequency: str) -> int:
    if frequency not in FREQUENCIES:
        raise ValueError("Frequency must be daily, weekly, biweekly or monthly")
    if amount < config.rules()["fractional"]["min_order_dollars"]:
        raise ValueError("Recurring buys need at least $1")
    return con.execute("INSERT INTO recurring(experiment_id,symbol,amount,frequency,next_run,created_at) VALUES(?,?,?,?,?,?)",
                       (exp_id, symbol.upper(), round(amount, 2), frequency, market_calendar.market_date().isoformat(),
                        config.now_iso())).lastrowid


def run_recurring(con: sqlite3.Connection, exp: dict, plan: dict, quotes: dict, market_open: bool) -> list[dict]:
    out = []
    today = market_calendar.market_date()
    for r in [dict(x) for x in con.execute("SELECT * FROM recurring WHERE experiment_id=? AND active=1 AND next_run<=?",
                                           (exp["id"], today.isoformat()))]:
        crypto = assets.is_crypto(r["symbol"])
        if not (crypto or market_open) or r["symbol"] not in quotes:
            continue
        res = engine.place(con, exp, plan, rules.Intent("BUY", r["symbol"], "recurring", amount=r["amount"]),
                           quotes[r["symbol"]], reason=f"Recurring {r['frequency']} buy of ${r['amount']:,.2f}")
        nxt = today + timedelta(days=FREQUENCIES[r["frequency"]])
        con.execute("UPDATE recurring SET next_run=?, last_run=?, last_result=? WHERE id=?",
                    (nxt.isoformat(), config.now_iso(), res["message"], r["id"]))
        out.append({"id": r["id"], "symbol": r["symbol"], "status": res["status"]})
    return out
