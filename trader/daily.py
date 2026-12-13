"""Daily Trades (code-ranked best setups for today) and Daily Analysis (a short report per analyzed asset)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from . import config, db, discipline, engine, llm, market_calendar, memory, timing


def _today_cycles(con, exp_id: int) -> list[dict]:
    d = market_calendar.market_date()
    start = datetime.combine(d, datetime.min.time(), config.ET).astimezone(timezone.utc).isoformat()
    return [dict(r) for r in con.execute(
        "SELECT id, started_at, plan_json, evidence_snapshot FROM cycles WHERE experiment_id=? AND plan_json IS NOT NULL "
        "AND started_at>=? ORDER BY started_at", (exp_id, start))]


def _latest_per_symbol(cycles: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for c in cycles:  # later cycles overwrite earlier ones
        plan = json.loads(c["plan_json"])
        for sym, st in (plan.get("setups") or {}).items():
            out[sym] = {"setup": st, "tech": (plan.get("technicals") or {}).get(sym) or {},
                        "asset": (plan.get("assets") or {}).get(sym) or {}, "cycle_id": c["id"], "at": c["started_at"],
                        "step": next((s for s in plan.get("steps", []) if s["symbol"] == sym), None)}
    return out


def _can_trade(sym: str, side: str, exp: dict, params: dict) -> tuple[bool, str]:
    """Only list trades this account and plan can actually place on Robinhood."""
    from . import setups
    if side == "long":
        return True, ""
    stock = not sym.endswith("-USD")
    if stock and exp["account_mode"] == "margin" and params.get("allow_short"):
        return True, ""
    if setups.FUTURE_PROXY.get(sym) and float(params.get("futures_max_margin_pct") or 0) > 0:
        return True, ""
    return False, ("needs a margin account and a plan that allows shorting" if stock else
                   "crypto can't be shorted on Robinhood except through futures, which this plan doesn't allow")


def trade_row(sym: str, st: dict, t: dict, price: float | None, name: str | None, exp: dict, params: dict,
              market_open: bool) -> dict | None:
    """One trade idea from a setup (measured odds) and technicals: direction, entry, timing, holding period and
    whether this account can place it. Shared by Daily trades and Top trades right now."""
    st, t = st or {}, t or {}
    best = st.get("best") or {}
    side = best.get("direction")
    d = st.get(side) or {}
    if not side or not d:
        return None
    crypto = sym.endswith("-USD")
    stretched = (t.get("bollinger_pct_b") or 0.5) > 0.85 or (t.get("rsi14") or 50) > 70
    support = (t.get("support") or [None])[0]
    if side == "long" and stretched:
        entry = f"Wait for a pullback toward {support:,.4g}" if support else "Wait for a pullback (price is stretched)"
    else:
        entry = "Enter now near the current price"
    when = ("Any time: crypto trades 24/7 (liquidity is thinner late at night and on weekends)" if crypto else
            "Now (market open), avoiding the first 15 minutes" if market_open else "At the next market open (after 9:45 am ET)")
    inst = d.get("instruments") or {}
    ways = {k: v.get("ev_pct_of_position", v.get("ev_pct_of_margin", v.get("ev_pct_of_premium"))) for k, v in inst.items()}
    best_way = max(ways, key=lambda k: ways[k] if ways[k] is not None else -1e9) if ways else "spot"
    ok, why_not = _can_trade(sym, side, exp, params)
    return {
        "tradable": ok, "not_tradable_because": why_not,
        "symbol": sym, "name": name, "direction": side, "price": price,
        "p_target": d.get("p_target"), "p_stop": d.get("p_stop"), "samples": d.get("samples"),
        "low_confidence": d.get("low_confidence"), "ev_pct": best.get("move_ev_pct"), "beats_cash": d.get("beats_cash"),
        "reward_to_risk": d.get("reward_to_risk"), "target": d.get("target"), "stop": d.get("stop"),
        "kelly_pct": d.get("kelly_pct"), "cash_hurdle_pct": d.get("cash_hurdle_pct"), "entry": entry, "when": when,
        # what the bot would actually put in: half-Kelly capped by the plan's maximum position size
        "size_pct": round(min(d.get("kelly_pct") or 0, float(params.get("max_position_pct", 1)) * 100), 1),
        "hold": f"Up to {st.get('horizon_days', 5)} days, or until the target or stop is hit",
        "best_way": best_way, "ways": ways, "technicals": t.get("label"), "regime": t.get("regime")}


def trades(limit: int = 10) -> dict:
    """Today's best trades by expected value that beat cash, with when to enter and how long to hold.
    Only trades this account and plan can place; others go to the watch list with the reason."""
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp:
            return {"trades": [], "note": "No portfolio running."}
        params = engine.active_plan(con, exp)["params"]
        latest = _latest_per_symbol(_today_cycles(con, exp["id"]))
    market_open = market_calendar.is_open()
    rows = []
    for sym, x in latest.items():
        r = trade_row(sym, x["setup"], x["tech"], x["asset"].get("price"), x["asset"].get("name"), exp, params,
                      market_open)
        if not r:
            continue
        r.update(chart_read=(x["asset"].get("chart_read") or {}).get("bias"),
                 bot=({"action": x["step"]["action"], "status": x["step"].get("status")} if x["step"] else None),
                 as_of=x["at"])
        rows.append(r)
    # Same bar as the bot's discipline rules: thin odds and credible bad news are only watched, never traded.
    with db.session() as con:
        for r in rows:
            if r["direction"] == "long":
                flags = discipline.recent_red_flags(con, exp["id"], r["symbol"], r.get("name"))
                if flags:
                    r["tradable"], r["not_tradable_because"] = False, "credible bad news: " + "; ".join(flags)
    # One standard for every tab: the Crypto Report's call (beats cash, enough history, technicals don't disagree).
    from . import crypto_report
    for r in rows:
        x = latest[r["symbol"]]
        r["call"] = crypto_report.recommend({"symbol": r["symbol"], "setup": x["setup"], "technicals": x["tech"]})
    good = [r for r in rows if r["beats_cash"] and r["tradable"] and (r["kelly_pct"] or 0) > 0
            and not r["low_confidence"] and r["call"]["action"] in ("BUY", "SHORT")]
    for r in rows:
        if r not in good and not r.get("not_tradable_because") and r["call"]["action"] not in ("BUY", "SHORT"):
            r["not_tradable_because"] = "; ".join(r["call"]["why"])
    good.sort(key=lambda r: (r["ev_pct"] or -99), reverse=True)
    rest = sorted((r for r in rows if r not in good), key=lambda r: (r["ev_pct"] or -99), reverse=True)
    return {"trades": good[:limit], "watch": rest[:5], "cash_hurdle_pct": good[0]["cash_hurdle_pct"] if good else None,
        "note": "Ranked by expected value from each asset's own history (target 3x ATR before a 2x ATR stop within "
                "5 days). Only setups that beat holding cash are listed as trades. Education, not financial advice."}


def pending_reports(limit: int = 3) -> list[tuple[str, dict]]:
    """Assets analyzed today that have no report yet, or that moved more than 4% since their report."""
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp:
            return []
        cycles = _today_cycles(con, exp["id"])
        latest = _latest_per_symbol(cycles)
        today = market_calendar.market_date().isoformat()
        done = {r["symbol"]: r["price_at"] for r in con.execute("SELECT symbol, price_at FROM asset_reports WHERE market_date=?",
                                                                (today,))}
    out = []
    for sym, x in latest.items():
        price = x["asset"].get("price")
        if sym in done and (not price or not done[sym] or abs(price / done[sym] - 1) < 0.04):
            continue
        out.append((sym, x))
        if len(out) >= limit:
            break
    return out


def write_report(sym: str, x: dict) -> dict:
    with db.session() as con:
        cyc = db.row(con, "SELECT evidence_snapshot, plan_json FROM cycles WHERE id=?", (x["cycle_id"],))
        facts_run = db.row(con, "SELECT output_json FROM model_runs WHERE cycle_id=? AND stage='extractor' AND status='OK'",
                           (x["cycle_id"],))
    ev = (json.loads(cyc["evidence_snapshot"] or "{}").get("compact") or {}).get("symbols", {}).get(sym, {})
    plan = json.loads(cyc["plan_json"] or "{}")
    facts = next((f for f in (json.loads(facts_run["output_json"]) if facts_run else {}).get("symbols", [])
                  if f.get("symbol") == sym), {})
    mc = plan.get("market_context") or {}
    data = {"symbol": sym, "asset": x["asset"], "technicals": x["tech"], "measured_odds": x["setup"], "facts": facts,
            "news": [{k: n.get(k) for k in ("title", "publisher", "credibility")} for n in ev.get("news", [])[:5]],
            "discussion": [d.get("title") for d in ev.get("discussion", [])[:3]],
            "fear_greed": mc.get("fear_greed"), "funding": (mc.get("funding") or {}).get(sym.removesuffix("-USD")),
            "prediction_markets": mc.get("prediction_market_odds", [])[:3],
            "earlier_today": memory.recall([sym], per_key=4, budget_chars=1200)["assets"].get(sym, [])}
    started = time.time()
    rep = llm.AssetReport.model_validate(llm.call("reporter", llm.REPORT_PROMPT, data, llm.REPORT_SCHEMA)).model_dump()
    timing.record("asset_report", time.time() - started, {"model": config.cfg()["models"]["coach"]})
    now = config.now_iso()
    with db.session() as con:
        con.execute("INSERT INTO asset_reports(market_date,symbol,created_at,updated_at,price_at,cycle_id,report_json) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(market_date,symbol) DO UPDATE SET updated_at=excluded.updated_at, "
                    "price_at=excluded.price_at, cycle_id=excluded.cycle_id, report_json=excluded.report_json",
                    (market_calendar.market_date().isoformat(), sym, now, now, x["asset"].get("price"), x["cycle_id"],
                     json.dumps({**rep, "technicals": x["tech"].get("label"), "regime": x["tech"].get("regime"),
                                 "price": x["asset"].get("price"), "change_24h_pct": x["asset"].get("change_24h_pct"),
                                 "change_today_pct": x["asset"].get("change_vs_prev_close_pct"),
                                 "change_7d_pct": x["asset"].get("change_7d_pct"), "name": x["asset"].get("name")})))
        memory.write(con, "report", sym, "daily_analysis", f"{rep['verdict']}: {rep['headline']}", cycle_id=x["cycle_id"])
    return rep


def reports(date: str | None = None) -> list[dict]:
    d = date or market_calendar.market_date().isoformat()
    with db.session() as con:
        rows = db.rows(con, "SELECT symbol, updated_at, report_json FROM asset_reports WHERE market_date=? ORDER BY symbol", (d,))
    return [{"symbol": r["symbol"], "updated_at": r["updated_at"], **json.loads(r["report_json"])} for r in rows]
