"""Simulated Hyperliquid perpetual futures: long or short any listed coin, isolated margin, hourly funding.

Internal symbols look like "HL:BTC"; the analysis pipeline works on the coin ("BTC-USD") and only orders and the
ledger use the perp symbol. Opening a position moves no cash except the fee; its margin (notional / leverage) is
reserved from cash, and profit or loss is settled to cash when it closes, like futures.py. Funding is charged or
paid every hour from Hyperliquid's real funding history. Prices, the order book and funding are real
(hl_data, no account); the money is not. Nothing here can sign or send an order to Hyperliquid.
"""
from __future__ import annotations

import math
import sqlite3
import threading
import time
from datetime import datetime, timezone

from . import config, hl_data, ledger

PREFIX = "HL:"
EPS = 1e-9
MARKETS_TTL = 30          # seconds to reuse Hyperliquid's market list (one call covers every perp)

_markets: dict = {"at": 0.0, "data": {}}
_markets_lock = threading.Lock()


def cfg() -> dict:
    return config.rules()["hyperliquid"]


def is_perp(symbol: str) -> bool:
    return symbol.startswith(PREFIX)


def coin(symbol: str) -> str:
    """"HL:BTC", "BTC-USD" or "BTC" -> "BTC"."""
    return symbol.removeprefix(PREFIX).removesuffix("-USD").upper()


def symbol_for(any_symbol: str) -> str:
    return PREFIX + coin(any_symbol)


def coin_symbol(symbol: str) -> str:
    """The analysis symbol for a perp ("HL:BTC" -> "BTC-USD"); anything else is returned unchanged."""
    return coin(symbol) + "-USD" if is_perp(symbol) else symbol


def markets(force: bool = False) -> dict[str, dict]:
    """Every listed Hyperliquid perp: mark, mid, funding, open interest, volume, max leverage, size decimals."""
    with _markets_lock:
        if force or time.time() - _markets["at"] > MARKETS_TTL or not _markets["data"]:
            _markets["data"], _markets["at"] = hl_data.perp_contexts(), time.time()
        return _markets["data"]


def listed(any_symbol: str, mk: dict | None = None) -> bool:
    return coin(any_symbol) in (mk if mk is not None else markets())


def max_leverage(symbol: str, mk: dict | None = None) -> int:
    m = (mk if mk is not None else markets()).get(coin(symbol)) or {}
    return int(min(cfg()["max_leverage"], m.get("max_leverage") or 1))


def quote(symbol: str, m: dict, book: dict | None = None) -> dict:
    """A quote in the app's usual shape, plus Hyperliquid's own fields."""
    c = coin(symbol)
    price = (book or {}).get("mid") or m.get("mid") or m.get("mark")
    prev = m.get("prev_day_px")
    return {
        "symbol": PREFIX + c, "price": price, "quote_ts": (book or {}).get("ts") or config.now_iso(),
        "bid": (book or {}).get("bid"), "ask": (book or {}).get("ask"), "mark": m.get("mark"),
        "prev_close": prev, "instrument_type": "PERP", "exchange": "Hyperliquid", "name": f"{c} perpetual (Hyperliquid)",
        "funding_hourly": m.get("funding_hourly"), "open_interest": m.get("open_interest"),
        "day_volume_usd": m.get("day_volume_usd"), "max_leverage": m.get("max_leverage"),
        "sz_decimals": m.get("sz_decimals"), "source": "Hyperliquid public API (no account)",
    }


def quotes_for(symbols, with_book: bool = False) -> dict[str, dict]:
    """Quotes for perp symbols (or coins). with_book adds the real bid/ask (one more call per symbol)."""
    mk = markets()
    out = {}
    for s in symbols:
        m = mk.get(coin(s))
        if not m:
            continue
        book = None
        if with_book:
            try:
                book = hl_data.book(coin(s))
            except Exception:
                book = None
        out[PREFIX + coin(s)] = quote(s, m, book)
    return out


def brief(q: dict, held: dict | None = None) -> dict:
    """What the models see about a perp."""
    out = {"price": q.get("price"), "funding_apr_pct": round(q["funding_hourly"] * 24 * 365 * 100, 2)
           if q.get("funding_hourly") is not None else None,
           "funding_note": "positive = longs pay shorts this yearly rate, charged every hour",
           "open_interest_usd": round(q["open_interest"] * q["price"]) if q.get("open_interest") and q.get("price") else None,
           "day_volume_usd": round(q["day_volume_usd"]) if q.get("day_volume_usd") else None,
           "max_leverage": q.get("max_leverage")}
    if q.get("bid") and q.get("ask"):
        out["spread_bps"] = round((q["ask"] - q["bid"]) / q["price"] * 1e4, 2)
    if held:
        out["held"] = {"qty": held["qty"], "avg_price": held["avg_cost"], "leverage": held.get("leverage"),
                       "margin": round(held.get("margin") or 0, 2), "open_pnl": round(held.get("pnl") or 0, 2),
                       "liquidation_price": round(liquidation_price(held["qty"], held["avg_cost"], held.get("leverage") or 1,
                                                                    q.get("max_leverage") or 1), 6)}
    return out


# ---------------------------------------------------------------- position bookkeeping

def ensure_table(con: sqlite3.Connection) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS perp_positions (experiment_id INTEGER NOT NULL, symbol TEXT NOT NULL, "
                "leverage REAL NOT NULL, funded_until TEXT NOT NULL, PRIMARY KEY (experiment_id, symbol))")


def meta(con: sqlite3.Connection, exp_id: int) -> dict[str, dict]:
    ensure_table(con)
    return {r["symbol"]: dict(r) for r in con.execute("SELECT * FROM perp_positions WHERE experiment_id=?", (exp_id,))}


def maintenance_rate(max_lev: float) -> float:
    """Hyperliquid's maintenance margin: half the initial margin at the coin's maximum leverage."""
    return cfg()["maintenance_share_of_max_leverage"] / max(1.0, max_lev)


def liquidation_price(qty: float, avg: float, leverage: float, max_lev: float) -> float:
    """Isolated margin: the price at which margin + open P/L falls to the maintenance margin."""
    mm, inv = maintenance_rate(max_lev), 1 / leverage
    if qty > 0:
        return max(0.0, avg * (1 - inv) / (1 - mm))
    return avg * (1 + inv) / (1 + mm)


def unrealized(qty: float, avg: float, price: float) -> float:
    return qty * (price - avg)


def margin_in_use(positions: dict[str, dict]) -> float:
    return sum(p.get("margin") or 0.0 for s, p in positions.items() if is_perp(s))


def floor_size(qty: float, sz_decimals: int | None) -> float:
    f = 10 ** int(sz_decimals or 0)
    return math.floor(abs(qty) * f + 1e-9) / f


def open_position(con: sqlite3.Connection, exp_id: int, symbol: str, qty: float, price: float, order_id: int,
                  leverage: float) -> None:
    """qty > 0 long, < 0 short. Only the fee touches cash (charged by the caller)."""
    ensure_table(con)
    ledger.add_lot(con, exp_id, symbol, float(qty), price, order_id, "perp")
    con.execute("INSERT INTO perp_positions(experiment_id,symbol,leverage,funded_until) VALUES(?,?,?,?) "
                "ON CONFLICT(experiment_id,symbol) DO NOTHING", (exp_id, symbol, float(leverage), config.now_iso()))


def close_position(con: sqlite3.Connection, exp_id: int, symbol: str, qty: float, price: float, order_id: int) -> float:
    """Close `qty` (a positive amount) FIFO; realized P/L goes to cash. Returns the realized P/L."""
    lots = con.execute("SELECT id, remaining_qty, cost_per_share FROM lots WHERE experiment_id=? AND symbol=? "
                       "AND ABS(remaining_qty)>? ORDER BY id", (exp_id, symbol, EPS)).fetchall()
    left, realized = float(qty), 0.0
    for lot in lots:
        if left <= EPS:
            break
        sign = 1 if lot["remaining_qty"] > 0 else -1
        take = min(abs(lot["remaining_qty"]), left)
        rest = lot["remaining_qty"] - sign * take
        con.execute("UPDATE lots SET remaining_qty=? WHERE id=?", (0.0 if abs(rest) < EPS else rest, lot["id"]))
        realized += (price - lot["cost_per_share"]) * take * sign
        left -= take
    con.execute("INSERT INTO cash_ledger(experiment_id,ts,kind,amount,order_id,note) VALUES(?,?,?,?,?,?)",
                (exp_id, config.now_iso(), "perp_pnl", round(realized, 2), order_id, f"Close {symbol}"))
    if symbol not in ledger.positions(con, exp_id):
        con.execute("DELETE FROM perp_positions WHERE experiment_id=? AND symbol=?", (exp_id, symbol))
    return round(realized, 2)


def accrue_funding(con: sqlite3.Connection, exp_id: int, history=None) -> list[dict]:
    """Charge (or pay) every funding hour since each position was last funded, from Hyperliquid's real rates.
    Payment = position size x price x rate: positive rates cost longs and pay shorts. Idempotent."""
    history = history or hl_data.hl_funding
    held = {s: p for s, p in ledger.positions(con, exp_id).items() if is_perp(s)}
    if not held:
        return []
    now = config.now_utc()
    mk = ledger.marks(con, list(held))
    out = []
    for s, m in meta(con, exp_id).items():
        p = held.get(s)
        since = datetime.fromisoformat(m["funded_until"])
        if not p or (now - since).total_seconds() < 3600:
            continue
        price = float(mk[s]["price"]) if s in mk else p["avg_cost"]
        try:
            rows = history(coin(s), int(since.timestamp() * 1000) + 1, int(now.timestamp() * 1000))
        except Exception:
            continue             # Hyperliquid unreachable: try again next minute, nothing is skipped
        rows = [r for r in rows if datetime.fromisoformat(r["t"]) > since]
        if not rows:
            continue
        paid = sum(p["qty"] * price * r["rate"] for r in rows)
        con.execute("INSERT INTO cash_ledger(experiment_id,ts,kind,amount,note) VALUES(?,?,?,?,?)",
                    (exp_id, config.now_iso(), "funding", -round(paid, 4),
                     f"Hyperliquid funding {s}, {len(rows)} hour(s)"))
        last = max(datetime.fromisoformat(r["t"]) for r in rows)
        con.execute("UPDATE perp_positions SET funded_until=? WHERE experiment_id=? AND symbol=?",
                    (last.astimezone(timezone.utc).isoformat(), exp_id, s))
        out.append({"symbol": s, "hours": len(rows), "paid": round(paid, 4)})
    return out
