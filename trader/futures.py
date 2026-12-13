"""Simulated futures (CME via Robinhood): whole contracts, long or short, margin not full price, P/L = points x multiplier.

Internal symbols look like "/MES". Opening a contract moves no cash except fees; the initial margin is reserved
from buying power. Profit/loss is settled to cash when the position is closed.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta

from . import config, ledger, market_calendar

EPS = 1e-9


def is_future(symbol: str) -> bool:
    return symbol.startswith("/")


def spec(symbol: str) -> dict | None:
    return config.rules()["futures"]["contracts"].get(symbol.lstrip("/").upper())


def data_symbol(symbol: str) -> str:
    return spec(symbol)["data"]


def fee_per_side(symbol: str) -> float:
    f = config.rules()["futures"]
    return f["commission_per_side"] + spec(symbol)["exchange_fee"]


def session_open(ts: datetime | None = None) -> bool:
    """CME Globex: Sunday 6 pm to Friday 5 pm ET, with a daily 5-6 pm break (holidays not modeled)."""
    local = (ts or config.now_utc()).astimezone(config.ET)
    wd, t = local.weekday(), local.time()
    if wd == 5 or (wd == 6 and t < time(18)) or (wd == 4 and t >= time(17)):
        return False
    return not (time(17) <= t < time(18))


def quotes_for(symbols: list[str], fetched: dict[str, dict]) -> dict[str, dict]:
    """Map fetched Yahoo quotes (MES=F) onto internal symbols (/MES)."""
    out = {}
    for s in symbols:
        q = fetched.get(data_symbol(s))
        if q and q.get("price") is not None:
            out[s] = {**q, "symbol": s, "instrument_type": "FUTURE"}
    return out


def margin_in_use(positions: dict[str, dict]) -> float:
    return sum(spec(s)["initial_margin"] * abs(p["qty"]) for s, p in positions.items() if is_future(s))


def unrealized(symbol: str, qty: float, avg: float, price: float) -> float:
    return (price - avg) * spec(symbol)["multiplier"] * qty


def open_position(con: sqlite3.Connection, exp_id: int, symbol: str, contracts: int, price: float, order_id: int) -> None:
    """contracts > 0 long, < 0 short. Only fees touch cash."""
    ledger.add_lot(con, exp_id, symbol, float(contracts), price, order_id, "future")


def close_position(con: sqlite3.Connection, exp_id: int, symbol: str, contracts: int, price: float, order_id: int) -> float:
    """Close `contracts` (positive number) FIFO; realized P/L goes to cash. Returns realized P/L."""
    lots = con.execute("SELECT id, remaining_qty, cost_per_share FROM lots WHERE experiment_id=? AND symbol=? "
                       "AND ABS(remaining_qty)>? ORDER BY id", (exp_id, symbol, EPS)).fetchall()
    mult, left, realized = spec(symbol)["multiplier"], float(contracts), 0.0
    for lot in lots:
        if left <= EPS:
            break
        sign = 1 if lot["remaining_qty"] > 0 else -1
        take = min(abs(lot["remaining_qty"]), left)
        con.execute("UPDATE lots SET remaining_qty=? WHERE id=?", (lot["remaining_qty"] - sign * take, lot["id"]))
        realized += (price - lot["cost_per_share"]) * mult * take * sign
        left -= take
    con.execute("INSERT INTO cash_ledger(experiment_id,ts,kind,amount,order_id,note) VALUES(?,?,?,?,?,?)",
                (exp_id, config.now_iso(), "futures_pnl", round(realized, 2), order_id, f"Close {symbol}"))
    return round(realized, 2)
