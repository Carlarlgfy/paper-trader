"""Top trades right now: the best trades for YOUR portfolio at this moment, sized and checked against its limits.

Sources, freshest wins per symbol:
  - the all-coin Crypto Report (every Robinhood coin; the math is refreshed if it's more than 20 minutes old),
  - the bot's latest trading cycle (stocks/ETFs it analyzed, and anything else it looked at).
Each idea uses the same row logic as Daily trades (daily.trade_row): measured odds, expected value after costs,
entry, timing and holding period. On top of that this module adds what matters for acting now:
  - a suggested size in dollars (half-Kelly from the odds, capped by the plan's max position size),
  - whether it can be done right now, or what's in the way (cash, a free position slot, the market being closed,
    the account type), and what to sell first when cash or a slot is missing,
  - holdings the analysis says to sell (weak technicals and a long setup that doesn't pay).
"""
from __future__ import annotations

import json
import threading
from datetime import datetime

from . import config, crypto_report, daily, db, discipline, engine, horizons, ledger, market_calendar, rules, setups

STALE_MINUTES = 20


def _refresh_in_background() -> bool:
    if crypto_report.building():
        return True
    last = crypto_report.latest()
    if last and (config.now_utc() - datetime.fromisoformat(last["created_at"])).total_seconds() < STALE_MINUTES * 60:
        return False
    threading.Thread(target=crypto_report.refresh, kwargs={"with_ai": False}, daemon=True).start()
    return True


def _cycle_ideas(con, exp_id: int) -> dict[str, dict]:
    row = db.row(con, "SELECT started_at, plan_json FROM cycles WHERE experiment_id=? AND status='OK' AND plan_json IS NOT "
                      "NULL ORDER BY started_at DESC LIMIT 1", (exp_id,))
    if not row:
        return {}
    plan = json.loads(row["plan_json"])
    out = {}
    for sym, st in (plan.get("setups") or {}).items():
        a = (plan.get("assets") or {}).get(sym) or {}
        out[sym] = {"setup": st, "tech": (plan.get("technicals") or {}).get(sym) or {}, "price": a.get("price"),
                    "name": a.get("name"), "as_of": row["started_at"], "source": "the bot's last trading cycle"}
    return out


def now(limit: int = 10) -> dict:
    refreshing = _refresh_in_background()
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp:
            return {"trades": [], "sells": [], "note": "No portfolio running.", "refreshing": refreshing}
        plan = engine.active_plan(con, exp)
        params = plan["params"]
        pf = ledger.portfolio(con, exp["id"])
        ctx = engine.build_context(con, exp, plan, None)  # buying power exactly as the rules engine computes it
        rebuys = discipline.rebuy_blocks(con, exp["id"], [c["symbol"] for c in (crypto_report.latest() or {}).get("coins", [])])
        power = {"crypto": rules.buying_power(ctx, "CRYPTOCURRENCY"), "stocks": rules.buying_power(ctx, "EQUITY")}
        ideas = _cycle_ideas(con, exp["id"])
        waiting = {r[0] for r in con.execute("SELECT symbol FROM orders WHERE experiment_id=? AND status IN ('QUEUED','OPEN')",
                                            (exp["id"],))}
    report = crypto_report.latest()
    if report:
        for c in report["coins"]:
            prev = ideas.get(c["symbol"])
            if not prev or prev["as_of"] < report["created_at"]:
                ideas[c["symbol"]] = {"setup": c.get("setup"), "tech": c.get("technicals"), "price": c.get("price"),
                                      "name": c.get("name"), "as_of": report["created_at"], "source": "the all-coin Crypto Report",
                                      "call": c.get("recommendation")}
    market_open = market_calendar.is_open()
    held = {p["symbol"]: p for p in pf["positions"]}
    equity = pf["equity"]
    slots_free = max(0, params["max_positions"] - len(held))
    rows, sells = [], []
    for sym, x in ideas.items():
        r = daily.trade_row(sym, x["setup"], x["tech"], x["price"], x["name"], exp, params, market_open)
        if not r:
            continue
        r.update(as_of=x["as_of"], source=x["source"], held=sym in held,
                 held_value=round(held[sym]["value"], 2) if sym in held else None)
        # The same call as the Crypto Report (crypto_report.recommend): beats cash, enough history, technicals agree.
        rec = x.get("call") or crypto_report.recommend({"symbol": sym, "setup": x["setup"], "technicals": x["tech"]})
        call = rec.get("action")
        if sym in held and (call == "SELL" or (r["direction"] == "short" and not r["tradable"])):
            sells.append({**r, "action": "SELL", "why": rec.get("why") or
                          ["the measured odds favor a fall and the long setup doesn't pay"]})
            continue
        if call not in ("BUY", "SHORT"):
            continue
        if call == "BUY":   # the same bad-news rule the bot itself follows
            with db.session() as con:
                flags = discipline.recent_red_flags(con, exp["id"], sym, x.get("name"))
            if flags:
                continue
        r["why"] = rec.get("why") or []
        r["strength"] = rec.get("strength")
        size = min((r["kelly_pct"] or 0) / 100, params["max_position_pct"]) * equity
        r["suggested_dollars"] = round(max(config.rules()["fractional"]["min_order_dollars"], size), 2)
        r["action"] = "BUY" if r["direction"] == "long" else "SHORT"
        r["futures_contract"] = setups.FUTURE_PROXY.get(sym) if r["action"] == "SHORT" and sym.endswith("-USD") else None
        blockers = []
        if not r["tradable"]:
            blockers.append(r["not_tradable_because"])
        if sym in waiting:
            blockers.append("an order for it is already waiting to fill")
        if r["action"] == "BUY" and sym in rebuys:
            blockers.append(f"sold less than 3 days ago: no buying back for about {rebuys[sym]:g} more hours")
        if r["action"] == "BUY" and sym not in held and slots_free == 0:
            blockers.append(f"no free position slot ({len(held)} of {params['max_positions']} used): sell a holding first")
        bp = power["crypto" if sym.endswith("-USD") else "stocks"]
        if r["action"] == "BUY" and bp < r["suggested_dollars"]:
            blockers.append(f"needs ${r['suggested_dollars']:,.2f} but buying power is ${bp:,.2f}: sell something first")
        if not sym.endswith("-USD") and not market_open:
            blockers.append("stock market closed: it would wait for the open")
        r["blockers"] = blockers
        r["can_do_now"] = not blockers
        r["score"] = round((r["ev_pct"] or 0) * (1.0 if not blockers else 0.9), 3)
        rows.append(r)
    rows.sort(key=lambda r: -r["score"])
    # What to sell to make room: the weakest holdings (sell calls first, then lowest expected value)
    ev_of = {sym: (daily.trade_row(sym, x["setup"], x["tech"], x["price"], x["name"], exp, params, market_open) or {})
             .get("ev_pct") for sym, x in ideas.items() if sym in held}
    weakest = sorted(held, key=lambda s: (s not in {x["symbol"] for x in sells}, ev_of.get(s) if ev_of.get(s) is not None else 0))
    return {"trades": rows[:limit], "sells": sells, "refreshing": refreshing,
            "account": {"equity": round(equity, 2), "buying_power": round(power["crypto"], 2),
                        "account_label": config.rules()["account_modes"][exp["account_mode"]]["label"], "positions": len(held),
                        "max_positions": params["max_positions"], "slots_free": slots_free,
                        "max_position_pct": params["max_position_pct"], "risk_level": plan.get("risk_level")},
            "make_room": [{"symbol": s, "value": round(held[s]["value"], 2), "ev_pct": ev_of.get(s)} for s in weakest[:3]],
            "crypto_report_at": report["created_at"] if report else None, "market_open": market_open,
            "note": "Ranked by expected value after costs from each asset's own history; sized with half-Kelly and capped "
                    "by your plan. The bot trades on its own; this list is for learning and for placing trades yourself. "
                    "Education, not financial advice."}


def hold_times(per_horizon: int = 8) -> dict:
    """The best buys for each holding period (5, 10, 20, 30 days), highest chance of reaching the target first,
    from the all-coin Crypto Report and the bot's latest cycle (freshest wins), plus your holdings' own plans."""
    report = crypto_report.latest()
    rows: dict[str, dict] = {}
    for c in (report or {}).get("coins", []):
        if c.get("ladder"):
            rows[c["symbol"]] = {"symbol": c["symbol"], "name": c.get("name"), "price": c.get("price"),
                                 "ladder": c["ladder"], "ladder_short": c.get("ladder_short"),
                                 "as_of": report["created_at"], "source": "Crypto Report"}
    mine, held = [], {}
    with db.session() as con:
        exp = engine.active_experiment(con)
        if exp:
            row = db.row(con, "SELECT started_at, plan_json FROM cycles WHERE experiment_id=? AND status='OK' AND "
                              "plan_json IS NOT NULL ORDER BY started_at DESC LIMIT 1", (exp["id"],))
            plan = json.loads(row["plan_json"]) if row else {}
            for sym, lad in (plan.get("hold_options") or {}).items():
                if sym not in rows or rows[sym]["as_of"] < row["started_at"]:
                    rows[sym] = {"symbol": sym, "name": ((plan.get("assets") or {}).get(sym) or {}).get("name"),
                                 "price": ((plan.get("assets") or {}).get(sym) or {}).get("price"), "ladder": lad,
                                 "ladder_short": (plan.get("hold_options_short") or {}).get(sym),
                                 "as_of": row["started_at"], "source": "the bot's last cycle"}
            held = {p["symbol"]: p for p in ledger.portfolio(con, exp["id"])["positions"]}
            plans_ = discipline.holds(con, exp["id"])
            stops = discipline.stop_levels(con, exp["id"], {s: {"qty": p["qty"], "avg_cost": p["avg_cost"]}
                                                           for s, p in held.items()},
                                           engine.active_plan(con, exp)["params"]["stop_loss_pct"])
            for s, p in held.items():
                h = plans_.get(s) or {}
                mine.append({"symbol": s, "value": round(p["value"], 2), "hold_days": h.get("hold_days"),
                             "hold_until": h.get("hold_until"), "target": h.get("target"), "why": h.get("basis"),
                             "stop": (stops.get(s) or {}).get("stop"), "price": p.get("mark")})
    for s in rows:
        rows[s]["held"] = s in held
    shorts = horizons.board(list(rows.values()), 5, "ladder_short")
    for picks in shorts.values():
        for x in picks:
            x["how"] = horizons.short_route(x["symbol"])
    lim = config.rules()["bot_discipline"]
    return {"horizons": list(horizons.HORIZONS), "board": horizons.board(list(rows.values()), per_horizon),
            "shorts": shorts, "top_short": horizons.top_short(shorts), "min_hold_days": lim["min_hold_days"], "five_day_only_if": lim["five_day_only_if"],
            "holdings": mine, "crypto_report_at": (report or {}).get("created_at"),
            "note": "For each holding period: setups that beat cash after costs with at least 20 similar past examples, "
                    "highest chance of reaching the target before the stop first. Targets and stops widen with longer "
                    "holds (the stop never past 25%). The bot holds at least 10 days; a 5-day trade only when its odds "
                    "are exceptional. Shorts are suggestions only: the bot never places them. Measured from about a year of each asset's own history; past odds "
                    "are no guarantee. Education, not financial advice."}
