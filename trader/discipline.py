"""Trading discipline: rules code enforces on every step the bot plans, before the critic sees it.

Added after two days of live paper trading (Sep 25-26) showed the bot trading in and out too often (30 trades whose
costs exceeded the profit), buying a coin whose odds rested on too few past examples, and buying despite credible
scam/fraud news. The limits live in the rules file under "bot_discipline":
  - holding periods (Sep 30): every buy picks a hold of 5, 10, 20 or 30 days from the measured odds for that
    period (horizons.py); the position can't be sold before then unless its price reached the target. Holdings
    you start with (or add by hand) are held at least min_hold_hours (120 = 5 days), and anything else the bot
    bought or shorted as well. The stop-loss always protects every position, lock or not.
  - trims_per_symbol_per_day: how often it may sell half of the same holding in one day.
  - rebuy_cooloff_hours: no buying back a holding within this many hours of selling (or trimming) it, including
    after a stop-loss (Sep 28: NEAR was stopped out and bought back 11 minutes later at the same price).
  - min_trade_dollars: no buy or trim smaller than this (a full sale of a small leftover is still allowed).
  - stop_from_odds / max_stop_pct: each long position's automatic stop-loss sits where its measured odds assumed
    (about two normal daily moves below the price it was bought at, at most max_stop_pct), instead of one flat
    percentage for every asset (Sep 28: a flat 7% stop sold NEAR on an ordinary dip).
  - block_thin_odds: no buy (or short) when the measured odds come from fewer than 20 similar past setups.
  - red flags: no buy when a source at least red_flag_min_credibility reliable reports a scam, fraud, charges,
    a hack or exploit, a delisting or bankruptcy ABOUT THIS ASSET: the headline must name its ticker or name (news
    searches for common-word tickers like SENT return unrelated crime stories), anonymous chatter doesn't count,
    and neither do unconfirmed rumors.
The daily trade limit itself (all bot trades, buys and sells) is the plan's max_trades_per_day, fixed by the
"daily_trade_limit" setting; stop-loss exits are always allowed and don't count.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import config, market_calendar

RED_FLAG = re.compile(r"\b(scams?|scammers?|fraud\w*|charged|charges|indict\w*|lawsuits?|sued|hack(ed|s)?|exploit(ed|s)?|"
                      r"rug ?pulls?|ponzi|delist\w*|insolven\w*|bankrupt\w*|arrest\w*|money laundering|stolen|theft)\b",
                      re.I)
UNCONFIRMED = re.compile(r"\b(unconfirmed|rumou?rs?|alleged(ly)?|speculat\w*)\b", re.I)
BUYS = ("BUY", "BUY_CALL")


def limits() -> dict:
    return config.rules()["bot_discipline"]


def _names_it(text: str, symbol: str, name: str | None) -> bool:
    """Does the text actually talk about this asset (its ticker in capitals, or its name)?"""
    base = symbol.removesuffix("-USD")
    if re.search(rf"(?<![A-Za-z0-9]){re.escape(base)}(?![A-Za-z0-9])", text):
        return True
    words = [w for w in re.findall(r"[A-Za-z0-9]+", name or "") if len(w) >= 4 and w.lower() not in
             ("coin", "token", "protocol", "network", "finance", "inc", "corp", "holdings", "group", "trust", "class")]
    return bool(words) and re.search(rf"\b{re.escape(words[0])}\b", text, re.I) is not None


def red_flags(symbol: str, evidence_compact: dict, facts: list[dict], name: str | None = None) -> list[str]:
    """Credible reports of scams, fraud, charges, hacks, delistings... that are about this asset."""
    lim = limits()
    found = []
    item = ((evidence_compact or {}).get("symbols") or {}).get(symbol) or {}
    for bucket in ("news", "filings", "discussion"):
        for n in item.get(bucket) or []:
            text = n.get("title") or n.get("description") or ""
            if RED_FLAG.search(text) and (n.get("credibility") or 0) >= lim["red_flag_min_credibility"] \
                    and _names_it(text, symbol, name):
                found.append(f"{n.get('publisher') or n.get('source_tier') or bucket}: \"{text[:110]}\"")
    for f in facts or []:
        if f.get("symbol") != symbol:
            continue
        for text in (f.get("facts") or []) + (f.get("concerns") or []):
            if RED_FLAG.search(text) and not UNCONFIRMED.search(text) and _names_it(text, symbol, name):
                found.append(f"reported fact: \"{text[:110]}\"")
    return found[:3]


def recent_red_flags(con, exp_id: int, symbol: str, name: str | None = None) -> list[str]:
    """Red flags from the most recent news the bot collected for this symbol today (for the Daily trades and Top
    trades tabs, so they never list a buy the bot itself would refuse)."""
    import json
    day_start = datetime.combine(market_calendar.market_date(), datetime.min.time(), config.ET).isoformat()
    row = con.execute("SELECT id, evidence_snapshot FROM cycles WHERE experiment_id=? AND started_at>=? AND "
                      "evidence_snapshot LIKE ? ORDER BY started_at DESC LIMIT 1",
                      (exp_id, day_start, f'%"{symbol}"%')).fetchone()
    if not row:
        return []
    ev = (json.loads(row["evidence_snapshot"] or "{}") or {}).get("compact") or {}
    out = con.execute("SELECT output_json FROM model_runs WHERE cycle_id=? AND stage='extractor' AND status='OK'",
                      (row["id"],)).fetchone()
    facts = (json.loads(out["output_json"]) if out and out["output_json"] else {}).get("symbols", [])
    return red_flags(symbol, ev, facts, name)


def _last_fill(con, exp_id: int, symbol: str, side: str) -> datetime | None:
    ts = con.execute("SELECT MAX(filled_at) FROM orders WHERE experiment_id=? AND symbol=? AND side=? AND "
                     "status='FILLED' AND trigger='model'", (exp_id, symbol, side)).fetchone()[0]
    return datetime.fromisoformat(ts) if ts else None


def set_hold(con, exp_id: int, symbol: str, hold_days: int, target: float | None, basis: str,
             start: datetime | None = None) -> str:
    """Lock a position for its planned holding period (a sale before then is refused unless its target was reached;
    the stop-loss always works). Returns the time the lock ends."""
    until = ((start or config.now_utc()) + timedelta(days=hold_days)).isoformat()
    con.execute("INSERT INTO position_holds(experiment_id,symbol,hold_days,hold_until,target,set_at,basis) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(experiment_id,symbol) DO UPDATE SET hold_days=excluded.hold_days, "
                "hold_until=excluded.hold_until, target=excluded.target, set_at=excluded.set_at, basis=excluded.basis",
                (exp_id, symbol, int(hold_days), until, target, config.now_iso(), basis))
    return until


def holds(con, exp_id: int) -> dict[str, dict]:
    return {r["symbol"]: dict(r) for r in con.execute("SELECT * FROM position_holds WHERE experiment_id=?", (exp_id,))}


def hold_locks(con, exp_id: int, symbols, now: datetime | None = None,
               prices: dict[str, float] | None = None) -> dict[str, float]:
    """symbol -> hours left before the bot may sell it (only symbols still locked). A position's planned holding
    period (position_holds) locks it until it ends or the price reaches its target; anything the bot bought or
    shorted without one is locked for min_hold_hours."""
    now = now or config.now_utc()
    hours = limits()["min_hold_hours"]
    planned = holds(con, exp_id)
    out = {}
    for s in symbols:
        h = planned.get(s)
        if h:
            left = (datetime.fromisoformat(h["hold_until"]) - now).total_seconds() / 3600
            p = (prices or {}).get(s)
            reached = bool(h["target"] and p and p >= h["target"])
            if left > 0 and not reached:
                out[s] = round(left, 1)
            continue
        for side in ("BUY", "SHORT"):
            t = _last_fill(con, exp_id, s, side)
            if t and now - t < timedelta(hours=hours):
                out[s] = round(hours - (now - t).total_seconds() / 3600, 1)
    return out


def rebuy_blocks(con, exp_id: int, symbols, now: datetime | None = None) -> dict[str, float]:
    """symbol -> hours left before the bot may buy back something it sold (any sale, stop-losses included)."""
    now = now or config.now_utc()
    hours = limits()["rebuy_cooloff_hours"]
    out = {}
    for s in symbols:
        ts = con.execute("SELECT MAX(filled_at) FROM orders WHERE experiment_id=? AND symbol=? AND side='SELL' AND "
                         "status='FILLED'", (exp_id, s)).fetchone()[0]
        if ts and now - datetime.fromisoformat(ts) < timedelta(hours=hours):
            out[s] = round(hours - (now - datetime.fromisoformat(ts)).total_seconds() / 3600, 1)
    return out


# --- per-position stop-losses from the measured odds ------------------------------------------------------------
def set_stop(con, exp_id: int, symbol: str, price: float, risk_pct: float | None, basis: str) -> float | None:
    """Store the stop for a long position: `risk_pct`% (the odds' stop distance) below `price`, capped."""
    if not limits()["stop_from_odds"] or not risk_pct or not price:
        return None
    stop = round(price * (1 - min(risk_pct / 100, limits()["max_stop_pct"])), 8)
    con.execute("INSERT INTO position_stops(experiment_id,symbol,stop_price,set_at,basis) VALUES(?,?,?,?,?) "
                "ON CONFLICT(experiment_id,symbol) DO UPDATE SET stop_price=excluded.stop_price, set_at=excluded.set_at, "
                "basis=excluded.basis", (exp_id, symbol, stop, config.now_iso(), basis))
    return stop


def starter_stops(con, exp_id: int, prices: dict[str, float], stop_loss_pct: float) -> None:
    """Holdings you bring in (a new portfolio, or units added by hand) start with the plan's flat stop under TODAY's
    price, not under what you originally paid: Sep 29, LINK was bought at $15.23, sat at $14.51 when the portfolio
    was rebuilt, and a stop 4% under the old cost sold it before the bot had even looked at it. The first analysis
    then moves each stop to where its measured odds put it. They are also held at least min_hold_hours (Sep 30: two
    rebuilds in a row trimmed LINK within minutes of starting)."""
    days = limits()["min_hold_hours"] / 24
    for s, price in prices.items():
        if price:
            set_stop(con, exp_id, s, price, stop_loss_pct * 100, f"{stop_loss_pct:.0%} under the price when you added it")
            set_hold(con, exp_id, s, days, None, f"you brought it in: held at least {days:g} days")


def stop_levels(con, exp_id: int, positions: dict, stop_loss_pct: float) -> dict[str, dict]:
    """symbol -> {stop, basis} for every held position: its own stop when one was set, else the plan's flat %."""
    stored = {r["symbol"]: r for r in con.execute("SELECT symbol, stop_price, basis FROM position_stops WHERE "
                                                  "experiment_id=?", (exp_id,))}
    for s in set(stored) - {s for s, p in positions.items() if p["qty"] > 0}:
        con.execute("DELETE FROM position_stops WHERE experiment_id=? AND symbol=?", (exp_id, s))  # position closed
    for (s,) in con.execute("SELECT symbol FROM position_holds WHERE experiment_id=?", (exp_id,)).fetchall():
        if not (positions.get(s) or {}).get("qty"):
            con.execute("DELETE FROM position_holds WHERE experiment_id=? AND symbol=?", (exp_id, s))
    out = {}
    for s, p in positions.items():
        if p["qty"] > 0 and s in stored:
            out[s] = {"stop": stored[s]["stop_price"], "basis": stored[s]["basis"]}
        elif p["qty"] > 0:
            out[s] = {"stop": p["avg_cost"] * (1 - stop_loss_pct), "basis": f"{stop_loss_pct:.0%} under the average cost"}
        elif p["qty"] < 0:
            out[s] = {"stop": p["avg_cost"] * (1 + stop_loss_pct), "basis": f"{stop_loss_pct:.0%} over the short price"}
    return out


def trims_today(con, exp_id: int, now: datetime | None = None) -> dict[str, int]:
    day = market_calendar.market_date(now or config.now_utc())
    counts: dict[str, int] = {}
    for r in con.execute("SELECT d.symbol, o.filled_at FROM decisions d JOIN orders o ON o.id=d.order_id WHERE "
                         "d.experiment_id=? AND d.proposed_action='TRIM' AND o.status='FILLED'", (exp_id,)):
        if r["filled_at"] and market_calendar.market_date(datetime.fromisoformat(r["filled_at"])) == day:
            counts[r["symbol"]] = counts.get(r["symbol"], 0) + 1
    return counts


def check(step: dict, *, setup_brief: dict | None, evidence_compact: dict, facts: list[dict], equity: float,
          buying_power: float, held_value: float | None, locks: dict[str, float], trims: dict[str, int],
          name: str | None = None, rebuys: dict[str, float] | None = None) -> str | None:
    """Why this step must be skipped, or None if the discipline rules allow it."""
    lim = limits()
    action, sym = step["action"], step["symbol"]
    if action == "SHORT" and lim.get("suggest_shorts_only"):
        return "Skipped: shorts are suggested to you on the Hold times tab, never placed by the bot."
    if action in BUYS or action == "SHORT":
        side = (setup_brief or {}).get("short" if action == "SHORT" else "long") or {}
        if lim["block_thin_odds"] and side.get("low_confidence"):
            return (f"Skipped: the odds for {sym} come from only {side.get('samples')} similar past setups (fewer "
                    "than 20), too few to trust.")
    if action in BUYS and sym in (rebuys or {}):
        return (f"Skipped: {sym} was sold less than {lim['rebuy_cooloff_hours']:g} hours ago (about {rebuys[sym]:g} h "
                "to go). Buying straight back after a sale just pays the spread twice.")
    if action in BUYS:
        flags = red_flags(sym, evidence_compact, facts, name)
        if flags:
            return f"Skipped: credible bad news about {sym}: " + "; ".join(flags)
    if action == "BUY":
        dollars = min(float(step.get("size_pct") or 0) * equity, buying_power)
        if dollars < lim["min_trade_dollars"]:
            return (f"Skipped: only about ${dollars:,.2f} could be bought, under the ${lim['min_trade_dollars']:g} "
                    "minimum trade (tiny trades cost more than they can earn).")
    if action in ("SELL", "TRIM", "COVER") and sym in locks:
        return (f"Skipped: {sym} is inside its planned holding period (about {locks[sym]:g} h to go, or until it "
                "reaches its target). The stop-loss still protects it; this stops quick in-and-out trades.")
    if action == "TRIM":
        if trims.get(sym, 0) >= lim["trims_per_symbol_per_day"]:
            return f"Skipped: {sym} was already trimmed today (at most {lim['trims_per_symbol_per_day']} trim a day)."
        if held_value is not None and held_value / 2 < lim["min_trade_dollars"]:
            return (f"Skipped: half of {sym} is only ${held_value / 2:,.2f}, under the ${lim['min_trade_dollars']:g} "
                    "minimum trade; sell all of it or keep it.")
    return None
