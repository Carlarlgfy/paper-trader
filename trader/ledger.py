"""Paper accounting: cash ledger with settlement, FIFO lots, marks and snapshots.

Invariant (tested): equity = cash + marked position value, and
change in equity = realized P/L + change in unrealized P/L (+ deposits).
"""
from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime, timezone

from . import config, market_calendar

EPS = 1e-9


def floor_cents(x: float) -> float:
    return math.floor(x * 100 + 1e-6) / 100


def floor_qty(x: float, decimals: int) -> float:
    f = 10 ** decimals
    return math.floor(x * f + 1e-6) / f


def deposit(con: sqlite3.Connection, exp_id: int, amount: float, note: str = "Starting fake cash") -> None:
    con.execute(
        "INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,note) VALUES(?,?,?,?,?,?)",
        (exp_id, config.now_iso(), "deposit", round(amount, 2), None, note),
    )


def add_lot(con: sqlite3.Connection, exp_id: int, symbol: str, qty: float, cost_per_share: float,
            order_id: int | None = None, source: str = "order") -> None:
    con.execute(
        "INSERT INTO lots(experiment_id,symbol,qty,remaining_qty,cost_per_share,opened_at,order_id,source) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (exp_id, symbol, qty, qty, cost_per_share, config.now_iso(), order_id, source),
    )


def cash_state(con: sqlite3.Connection, exp_id: int, on: date | None = None) -> dict:
    on = on or market_calendar.market_date()
    total = con.execute("SELECT COALESCE(SUM(amount),0) FROM cash_ledger WHERE experiment_id=?",
                        (exp_id,)).fetchone()[0]
    unsettled = con.execute(
        "SELECT COALESCE(SUM(amount),0) FROM cash_ledger WHERE experiment_id=? AND kind='sell' AND settles_on>?",
        (exp_id, on.isoformat()),
    ).fetchone()[0]
    return {"cash": round(total, 2), "unsettled": round(unsettled, 2), "settled": round(total - unsettled, 2)}


def positions(con: sqlite3.Connection, exp_id: int) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in con.execute(
        "SELECT symbol, remaining_qty, cost_per_share, opened_at FROM lots "
        "WHERE experiment_id=? AND ABS(remaining_qty)>? ORDER BY id", (exp_id, EPS)
    ):
        p = out.setdefault(r["symbol"], {"symbol": r["symbol"], "qty": 0.0, "cost_basis": 0.0,
                                         "opened_at": r["opened_at"]})
        p["qty"] += r["remaining_qty"]
        p["cost_basis"] += r["remaining_qty"] * r["cost_per_share"]
    for p in list(out.values()):
        if abs(p["qty"]) < EPS:
            del out[p["symbol"]]
            continue
        p["avg_cost"] = p["cost_basis"] / p["qty"]
        p["side"] = "short" if p["qty"] < 0 else "long"
    return out


def apply_buy(con: sqlite3.Connection, exp_id: int, symbol: str, notional: float, fill_price: float,
              order_id: int, qty_decimals: int = 6) -> float:
    qty = floor_qty(notional / fill_price, qty_decimals)
    if qty <= 0:
        raise ValueError("Order too small for a fractional share")
    add_lot(con, exp_id, symbol, qty, notional / qty, order_id, "order")
    con.execute(
        "INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,order_id,note) VALUES(?,?,?,?,?,?,?)",
        (exp_id, config.now_iso(), "buy", -round(notional, 2), None, order_id, f"Buy {symbol}"),
    )
    return qty


def apply_sell(con: sqlite3.Connection, exp_id: int, symbol: str, qty: float, fill_price: float,
               order_id: int, settles_on: date) -> dict:
    lots = con.execute(
        "SELECT id, remaining_qty, cost_per_share FROM lots WHERE experiment_id=? AND symbol=? "
        "AND remaining_qty>? ORDER BY id", (exp_id, symbol, EPS)
    ).fetchall()  # long lots only
    held = sum(l["remaining_qty"] for l in lots)
    if qty > held + EPS:
        raise ValueError(f"Cannot sell {qty} {symbol}; only {held} held (long-only)")
    left, basis = qty, 0.0
    for lot in lots:
        if left <= EPS:
            break
        take = min(lot["remaining_qty"], left)
        remaining = lot["remaining_qty"] - take
        con.execute("UPDATE lots SET remaining_qty=? WHERE id=?", (0.0 if remaining < EPS else remaining, lot["id"]))
        basis += take * lot["cost_per_share"]
        left -= take
    proceeds = round(qty * fill_price, 2)
    con.execute(
        "INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,order_id,note) VALUES(?,?,?,?,?,?,?)",
        (exp_id, config.now_iso(), "sell", proceeds, settles_on.isoformat(), order_id, f"Sell {symbol}"),
    )
    return {"proceeds": proceeds, "basis": basis, "realized_pnl": round(proceeds - basis, 4)}


def apply_short(con: sqlite3.Connection, exp_id: int, symbol: str, qty: float, fill_price: float,
                order_id: int, settles_on: date) -> float:
    """Sell borrowed shares: a negative lot plus the sale proceeds in cash (equity is unchanged)."""
    add_lot(con, exp_id, symbol, -qty, fill_price, order_id, "short")
    proceeds = round(qty * fill_price, 2)
    con.execute(
        "INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,order_id,note) VALUES(?,?,?,?,?,?,?)",
        (exp_id, config.now_iso(), "short", proceeds, settles_on.isoformat(), order_id, f"Short {symbol}"),
    )
    return proceeds


def apply_cover(con: sqlite3.Connection, exp_id: int, symbol: str, qty: float, fill_price: float, order_id: int) -> dict:
    """Buy back borrowed shares (FIFO over short lots). Profit = price shorted at - price covered at."""
    lots = con.execute("SELECT id, remaining_qty, cost_per_share FROM lots WHERE experiment_id=? AND symbol=? "
                       "AND remaining_qty<? ORDER BY id", (exp_id, symbol, -EPS)).fetchall()
    short = -sum(l["remaining_qty"] for l in lots)
    if qty > short + EPS:
        raise ValueError(f"Cannot cover {qty} {symbol}; only {short} short")
    left, entry_value = qty, 0.0
    for lot in lots:
        if left <= EPS:
            break
        take = min(-lot["remaining_qty"], left)
        remaining = lot["remaining_qty"] + take
        con.execute("UPDATE lots SET remaining_qty=? WHERE id=?", (0.0 if abs(remaining) < EPS else remaining, lot["id"]))
        entry_value += take * lot["cost_per_share"]
        left -= take
    cost = round(qty * fill_price, 2)
    con.execute(
        "INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,order_id,note) VALUES(?,?,?,?,?,?,?)",
        (exp_id, config.now_iso(), "cover", -cost, None, order_id, f"Cover {symbol}"),
    )
    return {"cost": cost, "entry_value": entry_value, "realized_pnl": round(entry_value - cost, 4)}


def charge(con: sqlite3.Connection, exp_id: int, kind: str, amount: float, note: str) -> None:
    """Fees, margin interest and borrow fees (always a debit)."""
    if amount > 0:
        con.execute("INSERT INTO cash_ledger(experiment_id,ts,kind,amount,note) VALUES(?,?,?,?,?)",
                    (exp_id, config.now_iso(), kind, -round(amount, 4), note))


def upsert_marks(con: sqlite3.Connection, quotes: dict[str, dict]) -> None:
    for sym, q in quotes.items():
        if not q or q.get("price") is None:
            continue
        con.execute(
            "INSERT INTO marks(symbol,price,ts,source,instrument_type,exchange,name,fetched_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(symbol) DO UPDATE SET price=excluded.price, ts=excluded.ts, source=excluded.source, "
            "instrument_type=COALESCE(excluded.instrument_type, marks.instrument_type), "
            "exchange=COALESCE(excluded.exchange, marks.exchange), name=COALESCE(excluded.name, marks.name), "
            "fetched_at=excluded.fetched_at",
            (sym, float(q["price"]), q.get("quote_ts") or config.now_iso(), q.get("source", "quote"),
             q.get("instrument_type"), q.get("exchange"), q.get("name"), config.now_iso()),
        )


def marks(con: sqlite3.Connection, symbols: list[str] | None = None) -> dict[str, dict]:
    rows = [dict(r) for r in con.execute("SELECT * FROM marks")]
    return {r["symbol"]: r for r in rows if symbols is None or r["symbol"] in symbols}


def portfolio(con: sqlite3.Connection, exp_id: int, on: date | None = None) -> dict:
    cash = cash_state(con, exp_id, on)
    pos = positions(con, exp_id)
    mk = marks(con, list(pos))
    value = basis = 0.0
    rows = []
    perp_meta = None
    for sym, p in sorted(pos.items()):
        m = mk.get(sym)
        price = float(m["price"]) if m else p["avg_cost"]
        if sym.startswith("HL:"):  # Hyperliquid perps: like futures, only the open P/L counts toward equity
            from . import perps
            perp_meta = perp_meta if perp_meta is not None else perps.meta(con, exp_id)
            lev = (perp_meta.get(sym) or {}).get("leverage") or 1.0
            val = perps.unrealized(p["qty"], p["avg_cost"], price)
            margin = abs(p["qty"]) * p["avg_cost"] / lev
            value += val
            rows.append({**p, "cost_basis": 0.0, "mark": price, "mark_ts": m["ts"] if m else None, "value": val,
                         "instrument_type": "PERP", "pnl": val, "name": f"{perps.coin(sym)} perpetual (Hyperliquid)",
                         "notional": abs(p["qty"]) * price, "leverage": lev, "margin": margin,
                         "pnl_pct": val / margin if margin else 0.0})
            continue
        if sym.startswith("/"):  # futures: only the open P/L counts toward equity (no cash was paid for the contract)
            from . import futures
            sp = futures.spec(sym)
            val = futures.unrealized(sym, p["qty"], p["avg_cost"], price)
            value += val
            rows.append({**p, "cost_basis": 0.0, "mark": price, "mark_ts": m["ts"] if m else None, "value": val,
                         "instrument_type": "FUTURE", "pnl": val, "name": sp["name"],
                         "notional": abs(p["qty"]) * price * sp["multiplier"],
                         "pnl_pct": val / (sp["initial_margin"] * abs(p["qty"])) if sp else 0.0})
            continue
        val = price * p["qty"]
        value += val
        basis += p["cost_basis"]
        rows.append({
            **p, "mark": price, "mark_ts": m["ts"] if m else None, "value": val,
            "instrument_type": m.get("instrument_type") if m else None,
            "pnl": val - p["cost_basis"], "pnl_pct": ((val - p["cost_basis"]) / abs(p["cost_basis"])) if p["cost_basis"] else 0.0,
        })
    return {
        "cash": cash["cash"], "settled_cash": cash["settled"], "unsettled_cash": cash["unsettled"],
        "positions_value": value, "cost_basis": basis, "unrealized_pnl": value - basis,
        "equity": cash["cash"] + value, "positions": rows,
    }


def snapshot(con: sqlite3.Connection, exp_id: int, pf: dict, source: str) -> None:
    con.execute(
        "INSERT INTO portfolio_snapshots(experiment_id,ts,cash,settled_cash,positions_value,cost_basis,equity,source) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (exp_id, config.now_iso(), pf["cash"], pf["settled_cash"], pf["positions_value"], pf["cost_basis"],
         pf["equity"], source),
    )


def day_open_equity(con: sqlite3.Connection, exp_id: int, d: date | None = None) -> float | None:
    """Equity at the start of market day d (last snapshot before the open, else the first one that day), plus any
    assets or cash you transferred in or out since, so a transfer is never mistaken for a trading gain or loss."""
    d = d or market_calendar.market_date()
    bounds = market_calendar.session(d)
    start = (bounds[0] if bounds else None)
    if start is not None:
        r = con.execute("SELECT ts, equity FROM portfolio_snapshots WHERE experiment_id=? AND ts<? ORDER BY ts DESC LIMIT 1",
                        (exp_id, start.astimezone(timezone.utc).isoformat())).fetchone()
        if r:
            return float(r["equity"]) + flows(con, exp_id, r["ts"])
    for r in con.execute("SELECT ts, equity FROM portfolio_snapshots WHERE experiment_id=? ORDER BY ts", (exp_id,)):
        if market_calendar.market_date(_parse(r["ts"])) == d:
            return float(r["equity"]) + flows(con, exp_id, r["ts"])
    return None


# --- transfers: holdings or cash you add or remove by hand (not trades) --------------------------------------------
def transfer_asset(con: sqlite3.Connection, exp_id: int, symbol: str, delta_qty: float, price: float,
                   note: str = "Changed by you") -> float:
    """Add (delta > 0) or remove (delta < 0) units at today's price with no cash and no trade. Returns the value."""
    if delta_qty > EPS:
        add_lot(con, exp_id, symbol, delta_qty, price, None, "transfer")
    elif delta_qty < -EPS:
        left = -delta_qty
        for lot in con.execute("SELECT id, remaining_qty FROM lots WHERE experiment_id=? AND symbol=? AND remaining_qty>? "
                               "ORDER BY id", (exp_id, symbol, EPS)).fetchall():
            if left <= EPS:
                break
            take = min(lot["remaining_qty"], left)
            rest = lot["remaining_qty"] - take
            con.execute("UPDATE lots SET remaining_qty=? WHERE id=?", (0.0 if rest < EPS else rest, lot["id"]))
            left -= take
        if left > 1e-6:
            raise ValueError(f"Can't remove more {symbol} than is held")
    else:
        return 0.0
    value = round(delta_qty * price, 2)
    con.execute("INSERT INTO transfers(experiment_id,ts,symbol,qty,price,value,note) VALUES(?,?,?,?,?,?,?)",
                (exp_id, config.now_iso(), symbol, delta_qty, price, value, note))
    return value


def transfer_cash(con: sqlite3.Connection, exp_id: int, amount: float, note: str = "Changed by you") -> float:
    if abs(amount) < 0.005:
        return 0.0
    con.execute("INSERT INTO cash_ledger(experiment_id,ts,kind,amount,settles_on,note) VALUES(?,?,?,?,?,?)",
                (exp_id, config.now_iso(), "transfer", round(amount, 2), None, note))
    con.execute("INSERT INTO transfers(experiment_id,ts,symbol,qty,price,value,note) VALUES(?,?,?,?,?,?,?)",
                (exp_id, config.now_iso(), "CASH", round(amount, 2), 1.0, round(amount, 2), note))
    return round(amount, 2)


def flows(con: sqlite3.Connection, exp_id: int, since: str | None = None, until: str | None = None) -> float:
    """Net value transferred in (+) or out (-) in (since, until]."""
    return float(con.execute("SELECT COALESCE(SUM(value),0) FROM transfers WHERE experiment_id=? AND ts>? AND ts<=?",
                             (exp_id, since or "", until or "9999")).fetchone()[0])


def equity_series(con: sqlite3.Connection, exp_id: int) -> list[float]:
    """Equity history in today's terms: each snapshot plus the transfers made after it, so drawdowns and pace
    reflect trading only."""
    moves = con.execute("SELECT ts, value FROM transfers WHERE experiment_id=? ORDER BY ts", (exp_id,)).fetchall()
    out = []
    for r in con.execute("SELECT ts, equity FROM portfolio_snapshots WHERE experiment_id=? ORDER BY ts", (exp_id,)):
        out.append(float(r["equity"]) + sum(m["value"] for m in moves if m["ts"] > r["ts"]))
    return out


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def filled_trades_today(con: sqlite3.Connection, exp_id: int, d: date | None = None,
                        counted_triggers: tuple = ("model",)) -> int:
    """Bot trades (buys and sells) filled on this market day. The user's own orders and protective exits
    (stop-losses, margin calls) don't count, and protective exits are always allowed."""
    d = d or market_calendar.market_date()
    count = 0
    marks_ = ",".join("?" for _ in counted_triggers)
    for r in con.execute(
        f"SELECT filled_at FROM orders WHERE experiment_id=? AND status='FILLED' AND trigger IN ({marks_})",
        (exp_id, *counted_triggers),
    ):
        if r["filled_at"] and market_calendar.market_date(_parse(r["filled_at"])) == d:
            count += 1
    return count
