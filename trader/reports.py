"""Daily report card per experiment and market date, with a reconciliation check and an optional coach lesson."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

from . import benchmarks, config, db, goals, ledger, llm, market_calendar


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def build(con, exp: dict, d: date) -> dict:
    bounds = market_calendar.session(d)
    if not bounds:
        raise ValueError(f"{d} is not a trading day")
    start_utc, end_utc = _utc(bounds[0]), _utc(datetime.combine(d, datetime.max.time(), config.ET))
    before = con.execute("SELECT * FROM portfolio_snapshots WHERE experiment_id=? AND ts<? ORDER BY ts DESC LIMIT 1",
                         (exp["id"], start_utc)).fetchone()
    if not before:
        before = con.execute("SELECT * FROM portfolio_snapshots WHERE experiment_id=? AND ts>=? ORDER BY ts LIMIT 1",
                             (exp["id"], start_utc)).fetchone()
    pf = ledger.portfolio(con, exp["id"], d)
    # Transfers you made during the day are not trading results: count them as part of the opening value.
    opening_equity = (float(before["equity"]) + ledger.flows(con, exp["id"], before["ts"], end_utc)) if before \
        else exp["starting_equity"]
    opening_unrealized = float(before["positions_value"] - before["cost_basis"]) if before else 0.0
    day_start = _utc(datetime.combine(d, datetime.min.time(), config.ET))
    orders = db.rows(con, "SELECT * FROM orders WHERE experiment_id=? AND ((ts>=? AND ts<=?) OR "
                          "(filled_at>=? AND filled_at<=?)) ORDER BY id",
                     (exp["id"], day_start, end_utc, day_start, end_utc))
    filled = [o for o in orders if o["status"] == "FILLED" and day_start <= (o["filled_at"] or "") <= end_utc]
    realized = sum(o["realized_pnl"] or 0 for o in filled)
    spread_cost = sum(abs(o["price"] - (o["quote_price"] or o["price"])) * o["qty"] for o in filled)
    decisions = db.rows(con, "SELECT id, ts, symbol, action, proposed_action, confidence, plain_english, risk_result, "
                             "order_id FROM decisions WHERE experiment_id=? AND ts>=? AND ts<=? ORDER BY id",
                        (exp["id"], _utc(datetime.combine(d, datetime.min.time(), config.ET)), end_utc))
    cycles = db.rows(con, "SELECT status, COUNT(*) n FROM cycles WHERE experiment_id=? AND started_at>=? AND started_at<=? "
                          "GROUP BY status", (exp["id"], _utc(datetime.combine(d, datetime.min.time(), config.ET)), end_utc))
    snaps = [r["equity"] + ledger.flows(con, exp["id"], r["ts"], end_utc) for r in con.execute(
        "SELECT ts, equity FROM portfolio_snapshots WHERE experiment_id=? AND ts<=? ORDER BY ts", (exp["id"], end_utc))]
    goal = goals.metrics(exp["starting_equity"], pf["equity"], exp["target_value"], exp["target_date"], exp["created_at"], snaps)
    bench = {}
    for name, state in benchmarks.load(con, exp["id"]).items():
        eq = benchmarks.equity(name, state)
        bench[name] = {"label": benchmarks.NAMES[name], "equity": eq,
                       "return": eq / state["start_equity"] - 1 if state["start_equity"] else 0}
    collection = con.execute("SELECT source_health FROM data_collections WHERE ts>=? AND ts<=? AND status='OK' "
                             "ORDER BY id DESC LIMIT 1", (start_utc, end_utc)).fetchone()
    change = pf["equity"] - opening_equity
    explained = realized + (pf["unrealized_pnl"] - opening_unrealized)
    return {
        "experiment_id": exp["id"], "experiment": exp["name"], "market_date": d.isoformat(),
        "opening_equity": opening_equity, "closing_equity": pf["equity"], "change": change,
        "daily_return": change / opening_equity if opening_equity else 0.0,
        "cumulative_return": pf["equity"] / exp["starting_equity"] - 1,
        "cash": pf["cash"], "settled_cash": pf["settled_cash"], "positions_value": pf["positions_value"],
        "realized_pnl": realized, "unrealized_pnl": pf["unrealized_pnl"],
        "unrealized_change": pf["unrealized_pnl"] - opening_unrealized,
        "spread_and_slippage_cost": spread_cost,
        "reconciliation": {"equity_change": change, "realized_plus_unrealized_change": explained,
                           "difference": change - explained, "ok": abs(change - explained) < 0.02},
        "trades": {"filled": len(filled), "rejected": sum(o["status"] == "REJECTED" for o in orders),
                   "queued": sum(o["status"] == "QUEUED" for o in orders),
                   "stop_losses": sum(o["trigger"] == "stop_loss" for o in filled)},
        "orders": [{k: o[k] for k in ("id", "ts", "symbol", "side", "status", "qty", "price", "notional", "trigger",
                                      "realized_pnl", "reason")} for o in orders],
        "decisions": decisions,
        "cycles": {r["status"]: r["n"] for r in cycles},
        "positions": [{k: p[k] for k in ("symbol", "qty", "avg_cost", "mark", "value", "pnl", "pnl_pct")}
                      for p in pf["positions"]],
        "benchmarks": bench, "goal": goal, "goal_sentence": goals.describe(goal),
        "source_health": json.loads(collection["source_health"]) if collection else None,
        "estimated_tax_note": ("Realized gains on positions held under a year are short-term and taxed as ordinary "
                               "income in a real account." if realized > 0 else None),
    }


def generate(exp_id: int, d: date, with_lesson: bool = True) -> dict:
    with db.session() as con:
        exp = db.row(con, "SELECT * FROM experiments WHERE id=?", (exp_id,))
        report = build(con, exp, d)
    lesson = None
    if with_lesson and config.cfg().get("daily_lesson", True):
        try:
            slim = {k: report[k] for k in ("market_date", "opening_equity", "closing_equity", "daily_return",
                                           "cumulative_return", "realized_pnl", "trades", "benchmarks",
                                           "goal_sentence", "spread_and_slippage_cost", "positions")}
            slim["decisions"] = [{k: x[k] for k in ("symbol", "action", "proposed_action", "confidence",
                                                    "plain_english", "risk_result")} for x in report["decisions"][-12:]]
            lesson = llm.Lesson.model_validate(llm.call("coach", llm.COACH_PROMPT, slim, llm.LESSON_SCHEMA)).model_dump()
        except Exception as exc:
            lesson = {"error": str(exc)[:300]}
    with db.session() as con:
        con.execute("INSERT INTO daily_reports(experiment_id,market_date,created_at,report_json,lesson) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(experiment_id,market_date) DO UPDATE SET created_at=excluded.created_at, "
                    "report_json=excluded.report_json, lesson=excluded.lesson",
                    (exp_id, d.isoformat(), config.now_iso(), json.dumps(report, default=str),
                     json.dumps(lesson) if lesson else None))
        db.event(con, "INFO" if report["reconciliation"]["ok"] else "ERROR", "REPORT",
                 f"Daily report {d.isoformat()}: {report['daily_return']:+.2%}",
                 {"reconciled": report["reconciliation"]["ok"]}, exp_id)
    return {**report, "lesson": lesson}
