"""Hold-time ladder: the same measured odds as setups.py, asked for 5, 10, 20 and 30 days of holding.

setups.base_rates already takes a holding period. For each horizon it looks back at every past day in the SAME
trend state and counts how often price reached the target before the stop within that many days. Longer holds get
a wider target and stop (the 5-day 3 x ATR / 2 x ATR, scaled by the square root of time, the way price ranges
grow), so a 30-day plan isn't judged on a 5-day-sized move. The stop never goes past the stop-loss the bot really
uses (bot_discipline.max_stop_pct, 25%), and the target stays 1.5x the stop distance. Nothing about the odds math
changes; only the question.

Used for:
  - the "Hold times" tab: the best buys for each holding period, highest chance of reaching the target first, and
    short ideas (suggestions only: the bot never places them),
  - the strategist: every BUY picks a hold_days from this ladder, at least min_hold_days (10) unless the 5-day
    setup is exceptional (bot_discipline.five_day_only_if); code then sizes it, sets its stop, and locks the
    position for that long (discipline.set_hold) so the bot holds instead of trading in and out.
"""
from __future__ import annotations

import math

from . import config, setups

HORIZONS = (5, 10, 20, 30)
MIN_SAMPLES = 20


def ladder(bars: list[dict], price: float | None, cost: float, direction: int = 1) -> dict[str, dict] | None:
    """{"5": {...}, "10": {...}, ...} odds per holding period (days), or None without enough history. direction +1
    is a buy (long), -1 a short (profit if it falls). `cost` is the one-way trading cost as a fraction."""
    if len(bars) < 80 or not price:
        return None
    c, _, _, atr = setups._series(bars)
    a = atr[-1]
    if a <= 0:
        return None
    cap = config.rules()["bot_discipline"]["max_stop_pct"]
    out = {}
    for h in HORIZONS:
        scale = math.sqrt(h / setups.HORIZON)
        ks = min(setups.K_STOP * scale, cap * price / a)   # the real stop-loss is capped, so measure with that stop
        kt = ks * setups.K_TARGET / setups.K_STOP
        br = setups.base_rates(bars, direction, kt, ks, h)
        if br["p_target"] is None:
            continue
        reward, risk = kt * a / price, ks * a / price
        move_ev = br["p_target"] * reward - br["p_stop"] * risk + br["p_timeout"] * br["avg_timeout_return"]
        ev = move_ev - 2 * cost
        hurdle = setups.cash_hurdle(h)
        x = {
            "hold_days": h, "direction": "long" if direction > 0 else "short", "trend_state": br["state"],
            "samples": br["samples"], "low_confidence": br["samples"] < MIN_SAMPLES,
            "p_target": round(br["p_target"], 3), "p_stop": round(br["p_stop"], 3),
            "p_timeout": round(br["p_timeout"], 3),
            "target": round(price * (1 + direction * reward), 8), "stop": round(price * (1 - direction * risk), 8),
            "reward_pct": round(reward * 100, 2), "risk_pct": round(risk * 100, 2),
            "reward_to_risk": round(reward / risk, 2) if risk else None,
            "move_ev_pct": round(move_ev * 100, 2), "ev_pct": round(ev * 100, 2),
            "ev_per_day_pct": round(ev * 100 / h, 3),
            "kelly_pct": round(setups.kelly([(br["p_target"], reward), (br["p_stop"], -risk),
                                             (br["p_timeout"], br["avg_timeout_return"])], 2 * cost) * 100, 1),
            "cash_hurdle_pct": round(hurdle * 100, 3), "beats_cash": ev > hurdle}
        x["allowed"] = allowed(x)
        out[str(h)] = x
    return out or None


def allowed(x: dict) -> bool:
    """May the bot use this holding period? At least min_hold_days (10), unless a shorter one is exceptional:
    a high chance of reaching the target and a big expected gain (bot_discipline.five_day_only_if)."""
    lim = config.rules()["bot_discipline"]
    if x["hold_days"] >= lim["min_hold_days"]:
        return True
    ex = lim["five_day_only_if"]
    return x["p_target"] >= ex["min_p_target"] and x["ev_pct"] >= ex["min_ev_pct"] and not x["low_confidence"]


def best_hold(lad: dict | None) -> dict | None:
    """The allowed holding period with the best expected gain per day, among those with enough samples that beat cash."""
    ok = [x for x in (lad or {}).values() if x["beats_cash"] and not x["low_confidence"] and x.get("allowed", True)]
    return max(ok, key=lambda x: x["ev_per_day_pct"]) if ok else None


def brief(lad: dict | None) -> dict | None:
    """What the strategist sees per symbol: each holding period's odds, compact."""
    if not lad:
        return None
    return {k: {f: v.get(f) for f in ("p_target", "p_stop", "samples", "low_confidence", "reward_pct", "risk_pct",
                                       "ev_pct", "ev_per_day_pct", "beats_cash", "allowed", "target", "stop")}
            for k, v in lad.items()}


def board(rows: list[dict], per_horizon: int = 8, key: str = "ladder") -> dict:
    """The best trades for each holding period from analyzed rows ({symbol, name, price, ladder, ladder_short, ...};
    `key` picks buys or shorts): only setups that beat cash after costs with at least MIN_SAMPLES past examples,
    highest probability of reaching the target first (expected value breaks ties)."""
    out = {}
    for h in HORIZONS:
        picks = []
        for r in rows:
            x = (r.get(key) or {}).get(str(h))
            if not x or not x["beats_cash"] or x["low_confidence"]:
                continue
            if x["direction"] == "short" and x["p_target"] < max(x["p_stop"], 0.15):
                continue   # a short that "wins" only by drifting sideways isn't an idea worth suggesting
            picks.append({"symbol": r["symbol"], "name": r.get("name"), "price": r.get("price"),
                          "held": r.get("held", False), "source": r.get("source"), **x})
        picks.sort(key=lambda p: (-p["p_target"], -p["ev_pct"]))
        out[str(h)] = picks[:per_horizon]
    return out


def top_short(shorts_board: dict) -> dict | None:
    """Her single best short idea across all holding periods (suggestion only): the biggest expected gain after
    costs among shorts with a real chance of working (at least 25% odds of reaching the target first)."""
    good = [x for rows in shorts_board.values() for x in rows if x["p_target"] >= 0.25]
    return max(good, key=lambda x: x["ev_pct"]) if good else None


def short_route(symbol: str) -> str:
    """How a short on this symbol could be done on Robinhood (the bot only suggests shorts, it never places them)."""
    if symbol.endswith("-USD"):
        fut = setups.FUTURE_PROXY.get(symbol)
        return (f"{fut} micro future, sold short (needs a futures account)" if fut else
                "Robinhood can't short this coin: selling or avoiding it is the way to act on it")
    return "short sale (needs a margin account) or a put option"


def cost_for(symbol: str) -> float:
    """One-way trading cost as a fraction, from the rules file's fill model."""
    book = config.rules()["fill_model_bps"]
    kind = "CRYPTOCURRENCY" if symbol.endswith("-USD") else "EQUITY"
    return book.get(kind, book["default"]) / 10_000
