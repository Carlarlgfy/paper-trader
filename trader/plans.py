"""The three trading plans. Deterministic templates; numbers never come from a model."""
from __future__ import annotations

import json
import math
import sqlite3

from . import config

COMMON_HOLD = [
    "Market is closed or the price quote is stale (older than the freshness limit).",
    "The daily loss breaker has tripped (new buys are blocked for the rest of the day).",
    "The daily trade limit has been used up (protective stop-loss exits still run).",
    "Evidence is missing or contradictory, or the critic model vetoes the idea.",
]

TEMPLATES: dict[str, dict] = {
    "conservative": {
        "label": "Conservative",
        "params": {"max_position_pct": 0.10, "min_confidence": 0.75, "max_trades_per_day": 2,
                   "stop_loss_pct": 0.03, "max_daily_loss_pct": 0.02, "max_positions": 5,
                   "allow_leveraged": False, "options_max_premium_pct": 0.0, "allow_short": False,
                   "futures_max_margin_pct": 0.0},
        "thesis": "Protect capital first. Take only high-conviction setups, keep each bet small, and cut losers quickly.",
        "entry_rules": ["Model confidence of at least 75% after the critic agrees.",
                        "Each position is at most 10% of equity, so one bad trade can't hurt much.",
                        "No leveraged or inverse ETFs, and no options."],
        "exit_rules": ["Sell if the price falls 3% below your average cost (automatic stop-loss).",
                       "Sell when the analyst model recommends it and the critic agrees."],
        "loss_behavior": "Stop opening new positions for the day after a 2% drop in total equity.",
        "risks": ["Slow progress; likely to lag a rising market because it holds a lot of cash.",
                  "Tight stops can sell on normal noise, then the stock recovers."],
    },
    "moderate": {
        "label": "Moderate",
        "params": {"max_position_pct": 0.20, "min_confidence": 0.68, "max_trades_per_day": 3,
                   "stop_loss_pct": 0.05, "max_daily_loss_pct": 0.03, "max_positions": 4,
                   "allow_leveraged": True, "options_max_premium_pct": 0.05, "allow_short": False,
                   "futures_max_margin_pct": 0.0},
        "thesis": "Balance opportunity and drawdown: medium-sized positions, a medium confidence bar, room for normal swings.",
        "entry_rules": ["Model confidence of at least 68% after the critic agrees.",
                        "Each position is at most 20% of equity (leveraged ETFs count at their multiple, e.g. 3x).",
                        "Options: may buy calls/puts with up to 5% of equity per trade (10% total)."],
        "exit_rules": ["Automatic stop-loss 5% below average cost. Options close at -50%, +100%, or the day before expiration.",
                       "Sell when the analyst recommends it and the critic agrees."],
        "loss_behavior": "Stop opening new positions for the day after a 3% drop in total equity.",
        "risks": ["A few losing trades in a row can erase a week of gains.",
                  "Results depend heavily on whether the model's confidence is well calibrated."],
    },
    "aggressive": {
        "label": "Aggressive",
        "params": {"max_position_pct": 0.40, "min_confidence": 0.60, "max_trades_per_day": 4,
                   "stop_loss_pct": 0.08, "max_daily_loss_pct": 0.05, "max_positions": 3,
                   "allow_leveraged": True, "options_max_premium_pct": 0.10, "allow_short": True,
                   "futures_max_margin_pct": 0.25},
        "thesis": "Concentrated, higher-variance experiment: big positions, a lower confidence bar, wide stops.",
        "entry_rules": ["Model confidence of at least 60% after the critic agrees.",
                        "Each position can be up to 40% of equity, so two or three positions can fill the account.",
                        "Leveraged/inverse ETFs allowed, counted at their multiple (a 3x fund gets a third of the limit).",
                        "Options: may buy calls/puts with up to 10% of equity per trade (20% total).",
                        "Margin accounts: may short sell stocks it expects to fall (stop-loss if the price rises 8%).",
                        "Futures: may go long or short micro/E-mini, gold, oil, Bitcoin and Ether futures with up to 25% of equity as margin."],
        "exit_rules": ["Automatic stop-loss 8% below average cost. Options close at -50%, +100%, or the day before expiration.",
                       "Sell when the analyst recommends it and the critic agrees."],
        "loss_behavior": "Stop opening new positions for the day after a 5% drop in total equity.",
        "risks": ["Large swings: one bad position can cost 3% or more of the account.",
                  "Concentration means a single news event can dominate the month.",
                  "Most likely to look great or terrible by luck over a short period."],
    },
    "one_shot": {
        "label": "One trade",
        "params": {"max_position_pct": 1.0, "min_confidence": 0.0, "max_trades_per_day": 1,
                   "stop_loss_pct": 0.5, "max_daily_loss_pct": 0.5, "max_positions": 1,
                   "allow_leveraged": False, "options_max_premium_pct": 0.0, "allow_short": False,
                   "futures_max_margin_pct": 0.0},
        "thesis": "One all-in pick: whatever has the best measured odds of reaching your target by the target date, "
                  "then hold it.",
        "entry_rules": ["Code measures every liquid coin's (and, while the market is open, top stock's) odds of "
                        "reaching the target by the date; the AI picks one of the best five and the critic checks it.",
                        "The whole account goes into that one pick. No second buy."],
        "exit_rules": ["No stop-loss: it holds through drops.",
                       "Sells everything once the account is worth the target."],
        "loss_behavior": "None: it rides the pick until the goal or the date.",
        "risks": ["All eggs in one basket: the account can lose most of its value.",
                  "Even the best odds of doubling are usually well under 50%."],
    },
}

PARAM_LIMITS = {
    "max_position_pct": (0.01, 1.0), "min_confidence": (0.0, 1.0), "max_trades_per_day": (1, 20),
    "stop_loss_pct": (0.005, 0.5), "max_daily_loss_pct": (0.005, 0.5), "max_positions": (1, 20),
}


AUTO = {
    "label": "Auto (adapts to your goal)",
    "thesis": "A risk dial recalculated every cycle from the gap to your goal and the trading days left: calm when "
              "there's time or you're ahead, bolder when time is short or after setbacks, protective once the goal is hit.",
    "entry_rules": ["Position size, confidence bar and allowed instruments (options, leveraged ETFs, futures, shorts) "
                    "scale with the risk dial."],
    "exit_rules": ["Stop-losses scale from 3% (dial 0) to 12% (dial 100); options close at -50%/+100%/before expiry."],
    "loss_behavior": "Daily loss breaker scales from 2% to 8% with the dial. Setbacks raise the dial if time is short.",
    "risks": ["Raising risk after losses means bigger swings both ways (it can dig a deeper hole).",
              "An extreme goal pushes the dial to maximum; the account may still miss it."],
}


def build(template: str, overrides: dict | None = None, goal: dict | None = None) -> dict:
    if template == "auto":
        params, lvl, why = adaptive_params(goal, (overrides or {}).get("max_trades_per_day"))
        return {"template": "auto", "label": AUTO["label"], "params": params, "risk_level": lvl, "risk_reason": why,
                "thesis": AUTO["thesis"], "permitted_instruments": ["Everything the dial allows (see entry rules)."],
                "entry_rules": AUTO["entry_rules"], "exit_rules": AUTO["exit_rules"],
                "loss_behavior": AUTO["loss_behavior"], "forced_hold": COMMON_HOLD, "risks": AUTO["risks"],
                "goal_snapshot": goal or {}}
    if template not in TEMPLATES:
        raise ValueError(f"Unknown plan template: {template}")
    base = TEMPLATES[template]
    params = dict(base["params"])
    for key, value in (overrides or {}).items():
        if key == "allow_leveraged" and value is not None:
            params[key] = bool(value)
            continue
        if value is None or key not in PARAM_LIMITS:
            continue
        lo, hi = PARAM_LIMITS[key]
        value = type(params[key])(value)
        if not lo <= value <= hi:
            raise ValueError(f"{key} must be between {lo} and {hi}")
        params[key] = value
    return {
        "template": template,
        "label": base["label"],
        "params": params,
        "thesis": base["thesis"],
        "permitted_instruments": ["US stocks and ETFs (including bond ETFs" +
                                  (" and leveraged/inverse ETFs" if params.get("allow_leveraged") else "") +
                                  "), and crypto. Long only, fractional amounts (Robinhood rules)."],
        "entry_rules": base["entry_rules"],
        "exit_rules": base["exit_rules"],
        "loss_behavior": base["loss_behavior"],
        "forced_hold": COMMON_HOLD,
        "risks": base["risks"],
        "goal_snapshot": goal or {},
    }


# Risk dial anchors: 0 = most careful, 0.8 = the Aggressive template, 1 = maximum (little time, far behind).
DIAL = {
    "max_position_pct": (0.10, 0.40, 0.60), "min_confidence": (0.75, 0.60, 0.55),
    "stop_loss_pct": (0.03, 0.08, 0.12), "max_daily_loss_pct": (0.02, 0.05, 0.08),
    "max_positions": (5, 3, 3), "options_max_premium_pct": (0.0, 0.10, 0.20),
    "futures_max_margin_pct": (0.0, 0.25, 0.40),
}


def risk_level(goal: dict | None) -> tuple[float, str]:
    """0..1 from the daily pace the goal still needs: less time or a bigger gap -> higher risk."""
    if not goal or goal.get("target_value") is None:
        return 0.5, "No target set, so the dial sits in the middle."
    daily = goal.get("required_daily_return")
    days = goal.get("remaining_trading_days")
    if goal.get("difficulty") == "reached":
        return 0.1, "Goal reached: the dial drops to protect the gains."
    if daily is None:
        return 0.3, "The target date has passed; trading carefully until you set a new goal."
    # 0.05%/day -> 0, 0.3%/day -> ~0.5, 1%/day -> ~0.8, 2%+/day -> 1 (log scale)
    lvl = (math.log10(max(daily, 1e-5)) - math.log10(0.0005)) / (math.log10(0.02) - math.log10(0.0005))
    lvl = max(0.0, min(1.0, lvl))
    return lvl, (f"Needs {daily:+.2%} per trading day for {days} day(s) to reach ${goal['target_value']:,.2f}: "
                 f"{'plenty of time, so it plays it safe' if lvl < 0.3 else 'a steady pace' if lvl < 0.6 else 'behind or short on time, so it takes more risk'}.")


def adaptive_params(goal: dict | None, max_trades: int | None = None) -> tuple[dict, float, str]:
    lvl, why = risk_level(goal)

    def lerp(lo, mid, hi):
        return lo + (mid - lo) * (lvl / 0.8) if lvl <= 0.8 else mid + (hi - mid) * ((lvl - 0.8) / 0.2)
    p = {k: lerp(*v) for k, v in DIAL.items()}
    p["max_positions"] = int(round(p["max_positions"]))
    p["options_max_premium_pct"] = p["options_max_premium_pct"] if lvl >= 0.3 else 0.0
    p["futures_max_margin_pct"] = p["futures_max_margin_pct"] if lvl >= 0.5 else 0.0
    p["allow_leveraged"] = lvl >= 0.35
    p["allow_short"] = lvl >= 0.6
    p["max_trades_per_day"] = int(max_trades or (2 if lvl < 0.3 else 3 if lvl < 0.7 else 4))
    return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in p.items()}, round(lvl, 3), why


def recommend(goal: dict | None) -> tuple[str, str]:
    """Pick a template for the 'Auto: match my goal' strategy from the required daily pace."""
    daily = (goal or {}).get("required_daily_return")
    if not goal or "target_value" not in goal or daily is None:
        return "moderate", "No usable goal, so Auto uses the balanced Moderate plan."
    if goal.get("difficulty") == "reached" or daily <= 0.001:
        return "conservative", f"Your goal needs only {daily:+.2%} a day, so Auto protects what you have (Conservative)."
    if daily <= 0.003:
        return "moderate", f"Your goal needs {daily:+.2%} a day, a realistic but active pace, so Auto uses Moderate."
    return "aggressive", (f"Your goal needs {daily:+.2%} a day, which is a steep pace, so Auto uses Aggressive. "
                          "Hard safety limits still apply, so it may fall short.")


def all_templates(goal: dict | None = None) -> list[dict]:
    return [build(name, goal=goal) for name in TEMPLATES]


def overrides_of(plan: dict) -> dict:
    return {"max_trades_per_day": (plan.get("overrides") or {}).get("max_trades_per_day")}


def create_version(con: sqlite3.Connection, experiment_id: int, template: str,
                   overrides: dict | None, actor: str, goal: dict | None = None) -> int:
    plan = build(template, overrides, goal)
    plan["overrides"] = overrides or {}
    version = con.execute("SELECT COUNT(*) FROM plan_versions WHERE experiment_id=?",
                          (experiment_id,)).fetchone()[0] + 1
    cur = con.execute(
        "INSERT INTO plan_versions(experiment_id,template,version,params_json,description,created_at,created_by) "
        "VALUES(?,?,?,?,?,?,?)",
        (experiment_id, template, version, json.dumps(plan["params"]), json.dumps(plan),
         config.now_iso(), actor),
    )
    return cur.lastrowid


def load_version(con: sqlite3.Connection, plan_version_id: int | None) -> dict | None:
    if not plan_version_id:
        return None
    r = con.execute("SELECT * FROM plan_versions WHERE id=?", (plan_version_id,)).fetchone()
    if not r:
        return None
    plan = json.loads(r["description"])
    plan.update({"id": r["id"], "version": r["version"], "created_at": r["created_at"],
                 "params": json.loads(r["params_json"])})
    return plan
