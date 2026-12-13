"""Shadow portfolios that answer "is the AI adding anything?".

spy_hold: all starting equity in SPY at the first available price, held.
sma_rule: a no-AI rule on the same watchlist, plan limits, fill model and settlement:
          buy when the 10-bar average is above the 20-bar average, sell when below.
Both start from the experiment's starting equity in cash.
"""
from __future__ import annotations

import json
import sqlite3

from . import config, ledger, market_calendar, rules

NAMES = {"spy_hold": "SPY buy-and-hold", "sma_rule": "Simple rule (no AI)"}


def _save(con: sqlite3.Connection, exp_id: int, name: str, state: dict) -> None:
    con.execute(
        "INSERT INTO benchmarks(experiment_id,name,state_json,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(experiment_id,name) DO UPDATE SET state_json=excluded.state_json, updated_at=excluded.updated_at",
        (exp_id, name, json.dumps(state), config.now_iso()),
    )


def load(con: sqlite3.Connection, exp_id: int) -> dict[str, dict]:
    return {r["name"]: json.loads(r["state_json"]) for r in
            con.execute("SELECT name, state_json FROM benchmarks WHERE experiment_id=?", (exp_id,))}


def init(con: sqlite3.Connection, exp_id: int, equity: float, spy_quote: dict | None) -> None:
    spy = {"start_equity": equity, "units": 0.0, "entry_price": None, "cash": equity, "last_price": None}
    if market_calendar.is_open():  # otherwise buy at the next open, like the bot would
        _enter_spy(spy, spy_quote)
    _save(con, exp_id, "spy_hold", spy)
    _save(con, exp_id, "sma_rule", {"start_equity": equity, "cash": equity, "positions": {},
                                    "unsettled": [], "trades": {}, "last_prices": {}, "log": []})
    for name in NAMES:
        con.execute("INSERT INTO benchmark_snapshots(experiment_id,name,ts,equity) VALUES(?,?,?,?)",
                    (exp_id, name, config.now_iso(), equity))


def add_flow(con: sqlite3.Connection, exp_id: int, amount: float) -> None:
    """You added (or removed) value by hand: give the comparison portfolios the same deposit or withdrawal, so they
    stay a fair comparison. SPY buy-and-hold puts it into SPY at the last price; the simple rule gets it as cash."""
    states = load(con, exp_id)
    spy = states.get("spy_hold")
    if spy:
        spy["start_equity"] += amount
        if spy["entry_price"] is None or not spy.get("last_price"):
            spy["cash"] += amount
        else:
            spy["units"] = max(0.0, spy["units"] + amount / spy["last_price"])
        _save(con, exp_id, "spy_hold", spy)
    sma = states.get("sma_rule")
    if sma:
        sma["start_equity"] += amount
        sma["cash"] += amount
        _save(con, exp_id, "sma_rule", sma)


def _enter_spy(state: dict, quote: dict | None) -> None:
    if state["entry_price"] is None and quote and quote.get("price"):
        price, _ = rules.fill_price(float(quote["price"]), "BUY", "ETF", config.rules())
        state.update(entry_price=price, units=state["cash"] / price, cash=0.0,
                     entry_ts=config.now_iso(), last_price=float(quote["price"]))


def equity(name: str, state: dict) -> float:
    if name == "spy_hold":
        if state["entry_price"] is None:
            return state["cash"]
        return state["units"] * (state.get("last_price") or state["entry_price"])
    value = sum(p["qty"] * state["last_prices"].get(s, p["avg_cost"]) for s, p in state["positions"].items())
    return state["cash"] + value


def mark(con: sqlite3.Connection, exp_id: int, quotes: dict[str, dict], snapshot: bool = True) -> dict[str, float]:
    states = load(con, exp_id)
    out = {}
    for name, state in states.items():
        if name == "spy_hold":
            if state["entry_price"] is None and market_calendar.is_open():
                _enter_spy(state, quotes.get("SPY"))
            if quotes.get("SPY", {}).get("price"):
                state["last_price"] = float(quotes["SPY"]["price"])
        else:
            for s, q in quotes.items():
                if q.get("price") and s in state["positions"]:
                    state["last_prices"][s] = float(q["price"])
        _save(con, exp_id, name, state)
        out[name] = equity(name, state)
        if snapshot:
            con.execute("INSERT INTO benchmark_snapshots(experiment_id,name,ts,equity) VALUES(?,?,?,?)",
                        (exp_id, name, config.now_iso(), out[name]))
    return out


def run_sma_rule(con: sqlite3.Connection, exp_id: int, account_mode: str, plan_params: dict,
                 quotes: dict[str, dict], watchlist: list[str]) -> list[str]:
    """One decision pass of the no-AI rule. Call only while the market is open."""
    states = load(con, exp_id)
    state = states.get("sma_rule")
    if not state:
        return []
    book = config.rules()
    today = market_calendar.market_date().isoformat()
    state["unsettled"] = [u for u in state["unsettled"] if u[1] > today]
    trades_today = state["trades"].get(today, 0)
    actions = []
    for s, q in quotes.items():
        if q.get("price"):
            state["last_prices"][s] = float(q["price"])
    # Exits first (stop-loss or trend down)
    for sym in list(state["positions"]):
        q, p = quotes.get(sym) or {}, state["positions"][sym]
        m = q.get("metrics") or {}
        if not q.get("price"):
            continue
        stop_hit = q["price"] <= p["avg_cost"] * (1 - plan_params["stop_loss_pct"])
        if stop_hit or (m.get("trend") == "down" and trades_today < plan_params["max_trades_per_day"]):
            price, _ = rules.fill_price(float(q["price"]), "SELL", q.get("instrument_type"), book)
            proceeds = round(p["qty"] * price, 2)
            state["cash"] += proceeds
            settle = market_calendar.add_trading_days(market_calendar.market_date(), book["settlement_trading_days"])
            state["unsettled"].append([proceeds, settle.isoformat()])
            del state["positions"][sym]
            if not stop_hit:
                trades_today += 1
            actions.append(f"SELL {sym} ({'stop-loss' if stop_hit else 'trend down'})")
    # Entries
    eq = equity("sma_rule", state)
    for sym in watchlist:
        q = quotes.get(sym) or {}
        m = q.get("metrics") or {}
        if (sym in state["positions"] or m.get("trend") != "up" or not q.get("price")
                or trades_today >= plan_params["max_trades_per_day"]
                or len(state["positions"]) >= plan_params["max_positions"]
                or q.get("instrument_type") not in book["fractional"]["eligible_instrument_types"]):
            continue
        unsettled = sum(u[0] for u in state["unsettled"])
        power = state["cash"] if book["account_modes"][account_mode]["trade_unsettled_funds"] else state["cash"] - unsettled
        notional = ledger.floor_cents(min(plan_params["max_position_pct"] * eq, power))
        if notional < book["fractional"]["min_order_dollars"]:
            continue
        price, _ = rules.fill_price(float(q["price"]), "BUY", q.get("instrument_type"), book)
        qty = ledger.floor_qty(notional / price, book["fractional"]["qty_decimals"])
        state["cash"] -= notional
        state["positions"][sym] = {"qty": qty, "avg_cost": notional / qty}
        trades_today += 1
        actions.append(f"BUY {sym} ${notional:,.2f}")
    state["trades"] = {today: trades_today}
    if actions:
        state["log"] = (state["log"] + [{"ts": config.now_iso(), "actions": actions}])[-50:]
    _save(con, exp_id, "sma_rule", state)
    return actions
