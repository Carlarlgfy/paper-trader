"""Margin account math (Reg T style, Robinhood Gold terms from the rules file).

Crypto and options are not marginable: they need cash and count 100% against equity.
"""
from __future__ import annotations

from . import config


def is_marginable(instrument_type: str | None) -> bool:
    return instrument_type not in config.rules()["margin"]["non_marginable"]


def summary(cash: float, positions: list[dict], equity: float) -> dict:
    m = config.rules()["margin"]
    long_mv = sum(p["value"] for p in positions if p["qty"] > 0 and is_marginable(p.get("instrument_type")))
    nonmarg = sum(p["value"] for p in positions if p["qty"] > 0 and not is_marginable(p.get("instrument_type")))
    short_mv = sum(-p["value"] for p in positions if p["qty"] < 0)
    can_borrow = equity >= m["min_equity_to_borrow"]
    initial = m["initial_long"] * long_mv + m["initial_short"] * short_mv + nonmarg
    maint = m["maintenance_long"] * long_mv + m["maintenance_short"] * short_mv + nonmarg
    excess = equity - initial
    return {
        "can_borrow": can_borrow, "long_marginable": long_mv, "short_value": short_mv, "non_marginable": nonmarg,
        "initial_requirement": initial, "maintenance_requirement": maint, "excess_equity": excess,
        "buying_power_marginable": max(0.0, excess / m["initial_long"]) if can_borrow else max(0.0, cash),
        "buying_power_cash_only": max(0.0, min(cash, excess)),
        "short_power": max(0.0, excess / m["initial_short"]) if can_borrow else 0.0,
        # The $2,000 minimum only gates NEW borrowing; an existing loan is always subject to maintenance.
        "borrowed": max(0.0, -cash), "margin_call": equity < maint and (long_mv + short_mv) > 0,
        "deficit": max(0.0, maint - equity),
    }


def daily_charges(cash: float, short_value: float) -> tuple[float, float]:
    """(interest, borrow_fee) for one calendar day."""
    m = config.rules()["margin"]
    borrowed = max(0.0, -cash - m["interest_free_amount"])
    return (borrowed * m["annual_interest"] / m["day_count"],
            short_value * m["short_borrow_fee_annual"] / m["day_count"])
