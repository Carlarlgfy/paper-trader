"""Experiments: non-destructive resets with user-entered fake cash and holdings."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, timedelta

from . import assets, benchmarks, config, discipline, futures, goals, ledger, market_calendar, options, plans, predictions

SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def default_target_date(today: date | None = None) -> date:
    """Last trading day of this month, or of next month if fewer than 10 trading days remain."""
    today = today or market_calendar.market_date()

    def month_end(y: int, m: int) -> date:
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        d = nxt - timedelta(days=1)
        while not market_calendar.is_trading_day(d):
            d -= timedelta(days=1)
        return d

    end = month_end(today.year, today.month)
    if len(market_calendar.trading_days(today, end)) < 10:
        end = month_end(today.year + (today.month == 12), today.month % 12 + 1)
    return end


def validate(payload: dict) -> dict:
    name = str(payload.get("name") or "").strip()[:60] or f"Experiment {market_calendar.market_date().isoformat()}"
    cash = float(payload.get("cash") or 0)
    if not 0 <= cash <= 10_000_000:
        raise ValueError("Fake cash must be between $0 and $10,000,000")
    holdings = []
    seen = set()
    for h in payload.get("holdings") or []:
        asset = h.get("asset") if h.get("asset") in assets.CLASSES else None
        sym = assets.normalize(str(h.get("symbol", "")), asset)
        if not sym:
            continue
        if not SYMBOL_RE.match(sym):
            raise ValueError(f"'{sym}' doesn't look like a ticker symbol")
        if sym in seen:
            raise ValueError(f"{sym} is listed twice; combine it into one row")
        seen.add(sym)
        try:
            qty, amount, cost = (float(h.get(k) or 0) for k in ("qty", "amount", "avg_cost"))
        except (TypeError, ValueError):
            raise ValueError(f"{sym}: shares, dollar amount and average cost must be numbers")
        if min(qty, amount, cost) < 0:
            raise ValueError(f"{sym}: numbers can't be negative")
        if qty <= 0 and amount <= 0:
            raise ValueError(f"{sym}: enter how much you own, either in dollars or in shares/coins")
        holdings.append({"symbol": sym, "asset": asset, "qty": qty or None, "amount": amount or None,
                         "avg_cost": cost or None})
    mode = payload.get("account_mode") or "cash"
    if mode not in config.rules()["account_modes"]:
        raise ValueError("Account type must be 'cash', 'limited_margin' or 'margin'")
    template = payload.get("plan") or "moderate"
    if template not in plans.TEMPLATES and template != "auto":
        raise ValueError("Strategy must be auto, conservative, moderate, aggressive or one_shot")
    today = market_calendar.market_date()
    target_date = date.fromisoformat(payload["target_date"]) if payload.get("target_date") else default_target_date()
    if payload.get("roll_target_date") and target_date < today:
        target_date = default_target_date()  # re-running a saved portfolio after its old date passed
    if target_date < today or target_date > today + timedelta(days=400):
        raise ValueError("Target date must be between today and about a year from now")
    target = payload.get("target_value")
    target = float(target) if target not in (None, "") else None
    if target is not None and target <= 0:
        raise ValueError("Target value must be positive")
    focus = payload.get("focus") or "crypto"
    if focus not in ("crypto", "balanced", "stocks", "hyperliquid"):
        raise ValueError("Focus must be crypto, balanced, stocks or hyperliquid")
    if focus == "hyperliquid" and holdings:
        raise ValueError("A Hyperliquid portfolio starts from cash only (Hyperliquid accounts hold USDC); "
                         "leave the holdings empty")
    if focus == "hyperliquid" and template == "one_shot":
        raise ValueError("The one-trade strategy buys spot coins, so it can't run a Hyperliquid portfolio")
    trades = payload.get("max_trades_per_day")
    return {"focus": focus, "name": name, "cash": round(cash, 2), "holdings": holdings, "account_mode": mode,
            "plan": template, "target_value": target, "target_date": target_date.isoformat(),
            "max_trades_per_day": int(trades) if trades not in (None, "") else None,
            "notes": str(payload.get("notes") or "")[:500]}


def preview(payload: dict, quotes: dict[str, dict]) -> dict:
    v = validate(payload)
    rows, warnings, value, basis = [], [], 0.0, 0.0
    frac = config.rules()["fractional"]
    for h in v["holdings"]:
        q = quotes.get(h["symbol"])
        if not q or q.get("price") is None:
            hint = " (for crypto, put it in the Crypto section, e.g. BTC)" if h["asset"] != "crypto" else ""
            raise ValueError(f"Couldn't get a price for {h['symbol']}; check the symbol{hint}")
        if q.get("instrument_type") not in frac["eligible_instrument_types"]:
            warnings.append(f"{h['symbol']} is a {q.get('instrument_type')}; the bot can hold it but won't buy more.")
        mark = float(q["price"])
        qty = round(h["qty"] if h["qty"] else h["amount"] / mark, 8)
        avg = h["avg_cost"] or mark
        cls = assets.asset_class(h["symbol"], q.get("instrument_type"))
        if h["asset"] and h["asset"] != cls:
            warnings.append(f"{h['symbol']} was entered under {assets.LABELS[h['asset']]} but it's counted as "
                            f"{assets.LABELS[cls]}.")
        rows.append({"symbol": h["symbol"], "qty": qty, "avg_cost": avg, "asset_class": cls, "mark": mark,
                     "mark_ts": q.get("quote_ts"), "value": mark * qty, "cost_basis": avg * qty,
                     "name": q.get("name"), "instrument_type": q.get("instrument_type")})
        value += mark * qty
        basis += avg * qty
    equity = v["cash"] + value
    if equity < 1:
        raise ValueError("Starting equity must be at least $1")
    goal = goals.metrics(equity, equity, v["target_value"], v["target_date"], config.now_iso(), [])
    if goal.get("difficulty") == "extreme":
        warnings.append(f"This target needs {goal['required_daily_return']:+.2%} every trading day. That is extreme; "
                        "expect large drawdowns." + (" The Auto strategy will take more risk to try to catch up."
                                                     if v["plan"] == "auto" else
                                                     " This fixed strategy will NOT take extra risk to catch up."))
    plan_preview = plans.build(v["plan"], {"max_trades_per_day": v["max_trades_per_day"]}, goal)
    auto_reason = plan_preview.get("risk_reason") if v["plan"] == "auto" else None
    alloc = assets.allocation(v["cash"], rows, {r["symbol"]: r["instrument_type"] for r in rows})
    return {"input": v, "holdings": rows, "allocation": alloc, "starting_cash": v["cash"], "holdings_value": value,
            "holdings_cost_basis": basis, "starting_equity": equity, "goal": goal,
            "goal_sentence": goals.describe(goal), "plan": plan_preview, "auto_reason": auto_reason, "warnings": warnings,
            "priced_at": config.now_iso()}


def create(con: sqlite3.Connection, payload: dict, quotes: dict[str, dict], actor: str = "user") -> int:
    pv = preview(payload, quotes)
    v = pv["input"]
    now = config.now_iso()
    old = con.execute("SELECT * FROM experiments WHERE status='active'").fetchall()
    for r in old:
        archive(con, r["id"], actor, reason="Replaced by a new experiment")
    cur = con.execute(
        "INSERT INTO experiments(name,created_at,status,account_mode,starting_cash,starting_equity,target_value,"
        "target_date,notes,focus) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (v["name"], now, "active", v["account_mode"], v["cash"], pv["starting_equity"], v["target_value"],
         v["target_date"], v["notes"], v["focus"]),
    )
    exp_id = cur.lastrowid
    ledger.deposit(con, exp_id, v["cash"])
    for h in pv["holdings"]:
        ledger.add_lot(con, exp_id, h["symbol"], h["qty"], h["avg_cost"], None, "initial")
    ledger.upsert_marks(con, {s: q for s, q in quotes.items() if q})
    plan_id = plans.create_version(con, exp_id, v["plan"], {"max_trades_per_day": v["max_trades_per_day"]},
                                   actor, pv["goal"])
    con.execute("UPDATE experiments SET plan_version_id=? WHERE id=?", (plan_id, exp_id))
    discipline.starter_stops(con, exp_id, {h["symbol"]: h["mark"] for h in pv["holdings"]},
                             plans.load_version(con, plan_id)["params"]["stop_loss_pct"])
    pf = ledger.portfolio(con, exp_id)
    ledger.snapshot(con, exp_id, pf, "created")
    benchmarks.init(con, exp_id, pf["equity"], quotes.get("SPY"))
    log(con, exp_id, actor, "created", None, {"preview": {k: pv[k] for k in
        ("starting_cash", "holdings", "allocation", "starting_equity", "goal", "warnings")}, "plan": v["plan"]})
    return exp_id


def archive(con: sqlite3.Connection, exp_id: int, actor: str, reason: str = "") -> None:
    before = dict(con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone())
    con.execute("UPDATE experiments SET status='archived', archived_at=? WHERE id=?", (config.now_iso(), exp_id))
    con.execute("UPDATE orders SET status='CANCELLED', reason=reason || ' (experiment archived)' "
                "WHERE experiment_id=? AND status='QUEUED'", (exp_id,))
    log(con, exp_id, actor, "archived", before, {"reason": reason})


def log(con: sqlite3.Connection, exp_id: int, actor: str, action: str, before, after) -> None:
    con.execute(
        "INSERT INTO experiment_events(experiment_id,ts,actor,action,before_json,after_json) VALUES(?,?,?,?,?,?)",
        (exp_id, config.now_iso(), actor, action, json.dumps(before, default=str) if before is not None else None,
         json.dumps(after, default=str) if after is not None else None),
    )


def plan_change_impact(con: sqlite3.Connection, exp_id: int, template: str, overrides: dict | None) -> dict:
    new = plans.build(template, overrides)
    pf = ledger.portfolio(con, exp_id)
    p = new["params"]
    conflicts = []
    for pos in pf["positions"]:
        share = pos["value"] / pf["equity"] if pf["equity"] else 0
        if share > p["max_position_pct"] + 1e-9:
            conflicts.append(f"{pos['symbol']} is {share:.0%} of equity; the new plan allows {p['max_position_pct']:.0%}. "
                             "The bot won't add to it, and won't force-sell it.")
    if len(pf["positions"]) > p["max_positions"]:
        conflicts.append(f"{len(pf['positions'])} positions open; the new plan allows {p['max_positions']}. "
                         "No new positions until some are sold.")
    return {"plan": new, "conflicts": conflicts}


def change_plan(con: sqlite3.Connection, exp_id: int, template: str, overrides: dict | None, actor: str = "user") -> int:
    exp = dict(con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone())
    if exp["status"] != "active":
        raise ValueError("Archived experiments are read-only")
    before = plans.load_version(con, exp["plan_version_id"])
    plan_id = plans.create_version(con, exp_id, template, overrides, actor)
    con.execute("UPDATE experiments SET plan_version_id=? WHERE id=?", (plan_id, exp_id))
    log(con, exp_id, actor, "plan_changed", {"plan_version_id": exp["plan_version_id"],
                                              "template": (before or {}).get("template")},
        {"plan_version_id": plan_id, "template": template, "overrides": overrides})
    return plan_id


def change_goal(con: sqlite3.Connection, exp_id: int, target_value: float, target_date: str, actor: str = "user",
                dry_run: bool = False) -> dict:
    """Move the goal of a running portfolio (holdings and history stay). The Auto risk dial follows it from the
    next cycle. Returns the goal math for the new target."""
    exp = dict(con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone() or {})
    if not exp:
        raise ValueError("No such portfolio")
    if exp["status"] != "active":
        raise ValueError("Archived portfolios are read-only")
    today = market_calendar.market_date()
    d = date.fromisoformat(str(target_date))
    if d <= today or d > today + timedelta(days=400):
        raise ValueError("Pick a target date after today and within about a year")
    target = float(target_value)
    if target <= 0:
        raise ValueError("The target must be a positive dollar amount")
    equity = ledger.portfolio(con, exp_id)["equity"]
    metrics = goals.metrics(exp["starting_equity"], equity, target, d.isoformat(), exp["created_at"],
                            ledger.equity_series(con, exp_id))
    if not dry_run:
        con.execute("UPDATE experiments SET target_value=?, target_date=? WHERE id=?", (target, d.isoformat(), exp_id))
        log(con, exp_id, actor, "goal_changed", {"target_value": exp["target_value"], "target_date": exp["target_date"]},
            {"target_value": target, "target_date": d.isoformat()})
    return {"goal": metrics, "summary": goals.describe(metrics)}


def change_account_mode(con: sqlite3.Connection, exp_id: int, mode: str, actor: str = "user") -> dict:
    """Switch the simulated Robinhood account type (e.g. cash -> Instant) without restarting the portfolio."""
    exp = dict(con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone() or {})
    if not exp or exp["status"] != "active":
        raise ValueError("Only the running portfolio can be changed")
    modes = config.rules()["account_modes"]
    if mode not in modes:
        raise ValueError("Account type must be " + ", ".join(modes))
    if exp["account_mode"] != mode:
        con.execute("UPDATE experiments SET account_mode=? WHERE id=?", (mode, exp_id))
        log(con, exp_id, actor, "account_type_changed", {"account_mode": exp["account_mode"]}, {"account_mode": mode})
    return {"account_mode": mode, "label": modes[mode]["label"]}


EDITABLE_CLASSES = ("stocks", "bonds", "crypto")


def adjust_holdings(con: sqlite3.Connection, exp_id: int, payload: dict, quotes: dict[str, dict],
                    dry_run: bool = False) -> dict:
    """Set the portfolio's stocks, bonds, crypto and cash to what you enter (while paused). Differences are recorded
    as transfers at today's prices, not trades: they don't count as the bot's profit or loss, the starting value and
    the goal move with them (same % goal), and the comparison portfolios get the same deposit or withdrawal.
    Options, futures, shorts and prediction contracts are left as they are."""
    exp = dict(con.execute("SELECT * FROM experiments WHERE id=?", (exp_id,)).fetchone() or {})
    if not exp or exp["status"] != "active":
        raise ValueError("Only the running portfolio can be edited")
    v = validate({"holdings": payload.get("holdings") or [], "cash": payload.get("cash"),
                  "target_date": exp["target_date"] if exp["target_date"] and exp["target_date"] >= market_calendar.market_date().isoformat() else None})
    rows = {r["symbol"]: r for r in preview({"holdings": v["holdings"], "cash": v["cash"]}, quotes)["holdings"]} \
        if v["holdings"] else {}
    for sym, r in rows.items():
        if r["asset_class"] not in EDITABLE_CLASSES:
            raise ValueError(f"{sym}: only stocks, ETFs, bonds and crypto can be edited here")
    current = {s: p for s, p in ledger.positions(con, exp_id).items()
               if p["qty"] > 0 and assets.asset_class(s, None) in EDITABLE_CLASSES
               and not (options.is_option(s) or futures.is_future(s) or predictions.is_prediction(s))}
    marks = ledger.marks(con, list(current))
    changes = []
    for sym in sorted(set(current) | set(rows)):
        old = current[sym]["qty"] if sym in current else 0.0
        new = rows[sym]["qty"] if sym in rows else 0.0
        price = rows[sym]["mark"] if sym in rows else float((marks.get(sym) or {}).get("price")
                                                            or current[sym]["avg_cost"])
        if abs(new - old) > 1e-9:
            changes.append({"symbol": sym, "from": old, "to": new, "delta": new - old, "price": price,
                            "value": round((new - old) * price, 2)})
    cash_now = ledger.cash_state(con, exp_id)
    cash_delta = round(v["cash"] - cash_now["cash"], 2)
    if cash_delta < 0 and -cash_delta > cash_now["settled"] + 0.005:
        raise ValueError(f"Only ${cash_now['settled']:,.2f} of cash is settled; unsettled sale proceeds can't be removed yet")
    flow = round(sum(c["value"] for c in changes) + cash_delta, 2)
    out = {"changes": changes, "cash_from": cash_now["cash"], "cash_to": v["cash"], "cash_change": cash_delta,
           "net_transfer": flow}
    start = exp["starting_equity"]
    new_target = (exp["target_value"] * (start + flow) / start) if exp["target_value"] and start > 0 else exp["target_value"]
    out.update(starting_equity_to=round(start + flow, 2), target_to=round(new_target, 2) if new_target else None)
    if start + flow < 1:
        raise ValueError("That would leave the portfolio with less than $1")
    if dry_run:
        return out
    canceled = []
    for c in changes:
        if c["delta"] < 0:  # orders waiting on units you removed can't fill anymore
            for o in con.execute("SELECT id FROM orders WHERE experiment_id=? AND symbol=? AND status IN ('QUEUED','OPEN')",
                                 (exp_id, c["symbol"])).fetchall():
                con.execute("UPDATE orders SET status='CANCELLED', reason=reason || ' (canceled: you changed this holding)' "
                            "WHERE id=?", (o["id"],))
                canceled.append(o["id"])
        ledger.transfer_asset(con, exp_id, c["symbol"], c["delta"], c["price"])
    added = {c["symbol"]: c["price"] for c in changes if c["delta"] > 0 and c["from"] == 0}
    if added and exp.get("plan_version_id"):
        discipline.starter_stops(con, exp_id, added, plans.load_version(con, exp["plan_version_id"])["params"]["stop_loss_pct"])
    ledger.transfer_cash(con, exp_id, cash_delta)
    con.execute("UPDATE experiments SET starting_equity=?, target_value=? WHERE id=?",
                (start + flow, new_target, exp_id))
    benchmarks.add_flow(con, exp_id, flow)
    ledger.upsert_marks(con, {s: q for s, q in quotes.items() if s in rows})
    ledger.snapshot(con, exp_id, ledger.portfolio(con, exp_id), "transfer")
    log(con, exp_id, "user", "holdings_changed", {"starting_equity": start, "target_value": exp["target_value"]},
        {**out, "canceled_orders": canceled})
    out["canceled_orders"] = canceled
    return out


def export(con: sqlite3.Connection, exp_id: int) -> dict:
    def q(sql: str) -> list[dict]:
        return [dict(r) for r in con.execute(sql, (exp_id,))]
    return {
        "experiment": q("SELECT * FROM experiments WHERE id=?"),
        "experiment_events": q("SELECT * FROM experiment_events WHERE experiment_id=? ORDER BY id"),
        "plan_versions": q("SELECT * FROM plan_versions WHERE experiment_id=? ORDER BY id"),
        "orders": q("SELECT * FROM orders WHERE experiment_id=? ORDER BY id"),
        "decisions": q("SELECT * FROM decisions WHERE experiment_id=? ORDER BY id"),
        "cash_ledger": q("SELECT * FROM cash_ledger WHERE experiment_id=? ORDER BY id"),
        "lots": q("SELECT * FROM lots WHERE experiment_id=? ORDER BY id"),
        "portfolio_snapshots": q("SELECT * FROM portfolio_snapshots WHERE experiment_id=? ORDER BY ts"),
        "benchmark_snapshots": q("SELECT * FROM benchmark_snapshots WHERE experiment_id=? ORDER BY ts"),
        "daily_reports": q("SELECT * FROM daily_reports WHERE experiment_id=? ORDER BY market_date"),
        "cycles": q("SELECT id, started_at, finished_at, status, error, trigger FROM cycles WHERE experiment_id=? ORDER BY started_at"),
        "model_runs": q("SELECT id, cycle_id, ts, stage, model, output_json, duration_s, status, error FROM model_runs WHERE experiment_id=? ORDER BY id"),
    }
