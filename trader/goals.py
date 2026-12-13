"""Monthly-goal mathematics on a real market calendar. Informational only: never changes limits."""
from __future__ import annotations

from datetime import date, datetime

from . import config, market_calendar


def max_drawdown(series: list[float]) -> float:
    peak, worst = None, 0.0
    for v in series:
        peak = v if peak is None else max(peak, v)
        if peak and peak > 0:
            worst = min(worst, v / peak - 1)
    return worst


def elapsed_trading_days(created_at: datetime, now: datetime) -> int:
    """Number of full sessions that closed after the experiment started."""
    count = 0
    for d in market_calendar.trading_days(market_calendar.market_date(created_at), market_calendar.market_date(now)):
        close = market_calendar.session(d)[1]
        if created_at < close <= now:
            count += 1
    return count


def metrics(start_equity: float, current_equity: float, target_value: float | None, target_date: str | None,
            created_at: str, equity_series: list[float], now: datetime | None = None) -> dict:
    now = now or config.now_utc()
    out: dict = {
        "start_equity": start_equity, "current_equity": current_equity,
        "cumulative_return": current_equity / start_equity - 1 if start_equity else 0.0,
        "max_drawdown": max_drawdown(equity_series + [current_equity]),
        "elapsed_trading_days": elapsed_trading_days(datetime.fromisoformat(created_at), now),
    }
    if not target_value or not target_date:
        return out
    target_d = date.fromisoformat(target_date)
    remaining = market_calendar.remaining_trading_days(target_d, now)
    gap = target_value - current_equity
    out.update({
        "target_value": target_value, "target_date": target_date, "gap": gap,
        "remaining_trading_days": remaining,
        "required_total_return": target_value / current_equity - 1 if current_equity > 0 else None,
    })
    if gap <= 0:
        out.update({"required_daily_return": 0.0, "difficulty": "reached"})
    elif remaining <= 0 or current_equity <= 0:
        out.update({"required_daily_return": None, "difficulty": "expired"})
    else:
        daily = (target_value / current_equity) ** (1 / remaining) - 1
        out["required_daily_return"] = daily
        out["difficulty"] = "extreme" if daily > 0.01 else "aggressive" if daily > 0.003 else "reasonable"
    span = target_value - start_equity
    out["progress"] = (current_equity - start_equity) / span if span else 1.0
    elapsed = out["elapsed_trading_days"]
    if elapsed > 0 and start_equity > 0 and current_equity > 0:
        pace = (current_equity / start_equity) ** (1 / elapsed) - 1
        out["actual_daily_pace"] = pace
        out["projection_at_current_pace"] = current_equity * (1 + pace) ** remaining
    return out


def describe(m: dict) -> str:
    """One plain-English sentence for prompts and the dashboard."""
    if "target_value" not in m:
        return "No target set."
    if m.get("difficulty") == "reached":
        return f"Target ${m['target_value']:,.2f} reached."
    if m.get("required_daily_return") is None:
        return "Target date has passed."
    return (f"${m['gap']:,.2f} to go in {m['remaining_trading_days']} trading days: needs "
            f"{m['required_daily_return']:+.2%} per day compounded ({m['difficulty']}).")
