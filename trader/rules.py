"""Deterministic rules engine: Robinhood parity rules + the active plan.

Pure functions only. No AI output can bypass these checks; models supply at most
a direction and a confidence, and this module decides whether and how much.
Every check is returned with a plain-English explanation for the "Why?" card.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime

from .assets import leverage
from .ledger import floor_cents

PROTECTIVE_TRIGGERS = ("stop_loss", "margin_call")
USER_TRIGGERS = ("manual", "recurring", "user_order")  # the user's own orders: not limited by the bot's trade cap


@dataclass
class Check:
    name: str
    passed: bool
    detail: str


@dataclass
class Intent:
    side: str                 # BUY or SELL
    symbol: str
    trigger: str = "model"    # model | manual | stop_loss
    confidence: float = 0.0
    fraction: float = 1.0     # SELL only: 0.5 = trim half the position
    amount: float | None = None  # user BUY: dollars requested
    size_pct: float | None = None  # model BUY: Kelly-based fraction of equity (still capped by the plan)
    qty: float | None = None     # user order: shares/coins requested


@dataclass
class Context:
    now: datetime
    market_open: bool
    quote: dict | None        # {price, quote_ts, instrument_type, exchange}
    account_mode: str
    cash: float
    settled_cash: float
    equity: float
    day_open_equity: float | None
    trades_today: int
    positions: dict           # symbol -> {qty, cost_basis, avg_cost, value?}
    plan: dict                # params
    rules: dict
    margin: dict | None = None  # margin.summary() for margin accounts


@dataclass
class Result:
    status: str               # APPROVED | QUEUED | REJECTED
    message: str
    notional: float = 0.0
    qty: float = 0.0
    checks: list[Check] = field(default_factory=list)

    @property
    def approved(self) -> bool:
        return self.status in ("APPROVED", "QUEUED")

    def to_dict(self) -> dict:
        return {"status": self.status, "message": self.message, "notional": self.notional,
                "qty": self.qty, "checks": [asdict(c) for c in self.checks]}


def buying_power(ctx: Context, instrument_type: str | None = None) -> float:
    """Cash accounts: settled cash. Limited margin: all cash. Margin: 2x excess equity for stocks/ETFs,
    cash only for crypto and options (not marginable)."""
    from .perps import margin_in_use   # cash posted as margin for Hyperliquid perps can't buy anything else
    if ctx.margin is not None:
        from .margin import is_marginable
        itype = instrument_type or (ctx.quote or {}).get("instrument_type")
        return max(0.0, ctx.margin["buying_power_marginable" if is_marginable(itype) else "buying_power_cash_only"]
                   - margin_in_use(ctx.positions))
    mode = ctx.rules["account_modes"].get(ctx.account_mode, {})
    power = ctx.cash if mode.get("trade_unsettled_funds") else min(ctx.cash, ctx.settled_cash)
    return max(0.0, power - margin_in_use(ctx.positions))


def position_value(ctx: Context, symbol: str) -> float:
    """Absolute exposure in a symbol (a short counts as positive exposure)."""
    p = ctx.positions.get(symbol)
    if not p:
        return 0.0
    if ctx.quote and ctx.quote.get("price"):
        return abs(p["qty"] * float(ctx.quote["price"]))
    return abs(p.get("value", p["cost_basis"]))


def position_room(ctx: Context, symbol: str) -> float:
    """Dollars that can still be added under the plan's per-position limit. Leveraged ETFs count
    their exposure (value x |leverage|), so a 3x fund gets a third of the normal dollar limit."""
    lev = abs(leverage(symbol))
    return ctx.plan["max_position_pct"] * ctx.equity / lev - position_value(ctx, symbol)


def buy_capacity(ctx: Context, symbol: str) -> float:
    """Largest dollar amount the plan and account would allow for a buy right now."""
    return max(0.0, floor_cents(min(position_room(ctx, symbol), buying_power(ctx))))


def _instrument_checks(ctx: Context, frac: dict) -> list[Check]:
    q = ctx.quote or {}
    kind, exch, price = q.get("instrument_type"), q.get("exchange"), q.get("price")
    ok_kind = kind in frac["eligible_instrument_types"]
    ok_exch = exch in frac["eligible_exchanges"]
    crypto = kind == "CRYPTOCURRENCY"
    ok_price = price is not None and (crypto or float(price) >= frac["min_share_price"])
    extra = []
    if crypto:
        base = str(q.get("symbol", "")).upper().removesuffix("-USD")
        listed = base in ctx.rules.get("crypto", {}).get("robinhood_us_coins", [base])
        extra.append(Check("Listed on Robinhood Crypto", listed,
                           f"{base} {'is' if listed else 'is not'} on Robinhood's US coin list."))
    return extra + [
        Check("Supported instrument", ok_kind and ok_exch,
              f"{kind or 'unknown type'} on {exch or 'unknown exchange'}; the bot can trade US stocks, ETFs "
              f"(including bond ETFs) and crypto, like a Robinhood account."),
        Check("Share price above $1" if not crypto else "Price available", ok_price,
              (f"Price ${float(price):,.4f}." if crypto else f"Price ${float(price):,.2f}.") if price is not None
              else "No price available."),
    ]


def _quote_fresh(ctx: Context) -> Check:
    q = ctx.quote or {}
    # Free CME futures data is ~10 minutes delayed and trades thinly overnight, so futures get a longer limit.
    limit = ctx.rules.get("max_quote_age_minutes_futures", ctx.rules["max_quote_age_minutes"]) \
        if q.get("instrument_type") == "FUTURE" else ctx.rules["max_quote_age_minutes"]
    if not q.get("quote_ts") or q.get("price") is None:
        return Check("Fresh price quote", False, "No usable quote; trading on unknown prices is not allowed.")
    age = (ctx.now - datetime.fromisoformat(q["quote_ts"])).total_seconds() / 60
    return Check("Fresh price quote", age <= limit, f"Quote is {age:.0f} min old (limit {limit} min).")


def evaluate(intent: Intent, ctx: Context) -> Result:
    plan, rules, frac = ctx.plan, ctx.rules, ctx.rules["fractional"]
    side = intent.side.upper()
    checks: list[Check] = [Check("Paper money only", True, "Simulated order in the local ledger; no broker is contacted.")]
    protective = intent.trigger in PROTECTIVE_TRIGGERS
    held = ctx.positions.get(intent.symbol)
    crypto = (ctx.quote or {}).get("instrument_type") == "CRYPTOCURRENCY" or intent.symbol.endswith("-USD")
    open_now = ctx.market_open or crypto

    if side in ("SHORT", "COVER"):
        return evaluate_short(intent, ctx)
    if held and held["qty"] < 0:
        held = None if side == "SELL" else held
        if side == "BUY":
            checks.append(Check("Close the short first", False, f"You're short {intent.symbol}; use Buy to cover."))
    if side == "SELL":
        checks.append(Check("Must own it to sell", bool(held),
                            "You don't own it. Selling what you don't own is short selling (margin accounts only: "
                            "use Short)." if not held else f"You hold {held['qty']:.6f} shares."))
    elif side == "BUY":
        checks += _instrument_checks(ctx, frac)
    else:
        return Result("REJECTED", f"Unknown side {side}", checks=checks)

    if crypto:
        checks.append(Check("Market hours", True, "Crypto trades 24/7."))
        checks.append(_quote_fresh(ctx))
    elif open_now:
        checks.append(Check("Market hours", True, "Market is open: regular session (9:30-4:00 ET, 1:00 on early-close days)."))
        checks.append(_quote_fresh(ctx))
    else:
        checks.append(Check("Market hours", rules.get("queue_orders_outside_hours", False),
                            "Market is closed. Robinhood queues fractional orders for the next open; "
                            "rules are re-checked when it fills."))

    if protective:
        checks.append(Check("Daily trade limit", True, "Protective exits are always allowed, even after the limit."))
    elif intent.trigger in USER_TRIGGERS:
        checks.append(Check("Daily trade limit", True, "Your own orders don't use up the bot's daily trade limit."))
    else:
        cap = int(plan["max_trades_per_day"])
        checks.append(Check("Daily trade limit", ctx.trades_today < cap,
                            f"{ctx.trades_today} of {cap} bot trades used today (your personal rule; "
                            f"FINRA's day-trading limit no longer exists; stop-losses don't count)."))

    user = intent.trigger in USER_TRIGGERS and bool(intent.amount or intent.qty)
    if side == "BUY" and user:
        price = float((ctx.quote or {}).get("price") or 0)
        want = intent.amount if intent.amount else (intent.qty or 0) * price
        power = buying_power(ctx)
        mode = rules["account_modes"].get(ctx.account_mode, {})
        checks.append(Check("Buying power", want <= power + 0.005,
                            f"Order ${want:,.2f} vs. ${power:,.2f} available ({mode.get('label', ctx.account_mode)})."))
        notional = floor_cents(want)
        checks.append(Check("Minimum order $1", notional >= frac["min_order_dollars"], f"Order size ${notional:,.2f}."))
        qty = 0.0
    elif side == "BUY":
        if ctx.day_open_equity:
            floor = ctx.day_open_equity * (1 - plan["max_daily_loss_pct"])
            checks.append(Check("Daily loss breaker", ctx.equity > floor,
                                f"Equity ${ctx.equity:,.2f} vs. breaker ${floor:,.2f} "
                                f"({plan['max_daily_loss_pct']:.0%} below today's start)."))
        if intent.trigger == "model":
            checks.append(Check("Confidence bar", intent.confidence >= plan["min_confidence"],
                                f"Model confidence {intent.confidence:.0%} vs. plan minimum {plan['min_confidence']:.0%}."))
        open_count = len(ctx.positions)
        if not held:
            checks.append(Check("Max open positions", open_count < plan["max_positions"],
                                f"{open_count} open vs. plan limit {plan['max_positions']}."))
        lev = leverage(intent.symbol)
        if lev != 1:
            allowed = plan.get("allow_leveraged", False)
            checks.append(Check("Leveraged/inverse ETF allowed", allowed,
                                f"{intent.symbol} moves about {lev:+.0f}x the index each day and resets daily, so it "
                                f"drifts over time. {'This plan allows it at reduced size.' if allowed else 'This plan does not allow leveraged funds.'}"))
        notional = buy_capacity(ctx, intent.symbol)
        if intent.size_pct is not None:
            notional = min(notional, floor_cents(max(0.0, intent.size_pct * ctx.equity - position_value(ctx, intent.symbol))))
            checks.append(Check("Kelly size", True, f"Sized at {intent.size_pct:.1%} of equity from the measured odds "
                                                  f"(half-Kelly), capped by the plan."))
        room = position_room(ctx, intent.symbol)
        checks.append(Check("Position size limit", room >= frac["min_order_dollars"],
                            f"Plan allows {plan['max_position_pct']:.0%} of equity per position"
                            f"{f' (divided by {abs(lev):.0f} for this {abs(lev):.0f}x fund)' if abs(lev) != 1 else ''} "
                            f"(${max(room, 0):,.2f} of room left in {intent.symbol})."))
        power = buying_power(ctx)
        mode = rules["account_modes"].get(ctx.account_mode, {})
        checks.append(Check("Buying power", power >= frac["min_order_dollars"],
                            f"${power:,.2f} available ({mode.get('label', ctx.account_mode)}: unsettled sale "
                            f"proceeds {'can' if mode.get('trade_unsettled_funds') else 'cannot'} be used)."))
        checks.append(Check("Minimum order $1", notional >= frac["min_order_dollars"],
                            f"Order size ${notional:,.2f}."))
        qty = 0.0
    else:
        from .ledger import floor_qty
        frac_sell = min(max(intent.fraction, 0.0), 1.0)
        if held and intent.qty:
            frac_sell = min(1.0, intent.qty / held["qty"])
        qty = (held["qty"] if frac_sell >= 0.999999 else floor_qty(held["qty"] * frac_sell, frac["qty_decimals"])) if held else 0.0
        notional = 0.0
        if held and ctx.quote and ctx.quote.get("price"):
            notional = round(qty * float(ctx.quote["price"]), 2)
        if held and frac_sell < 1:
            checks.append(Check("Minimum order $1", notional >= frac["min_order_dollars"],
                                f"Trimming {frac_sell:.0%} of the position = ${notional:,.2f}."))

    failed = [c for c in checks if not c.passed]
    if failed:
        return Result("REJECTED", "Blocked: " + "; ".join(c.name for c in failed), 0.0, 0.0, checks)
    if not open_now:
        return Result("QUEUED", f"{side} {intent.symbol} queued for the next market open", notional, qty, checks)
    return Result("APPROVED", f"{side} {intent.symbol} approved", notional, qty, checks)


def protective_exits(positions: dict, quotes: dict, plan: dict, stops: dict | None = None) -> list[dict]:
    """Positions whose price is at or below their stop-loss: the position's own stop when given (set from its
    measured odds), otherwise the plan's flat percentage."""
    out = []
    for sym, p in positions.items():
        price = (quotes.get(sym) or {}).get("price")
        if price is None:
            continue
        if p["qty"] < 0:  # short: losing when the price rises
            stop = p["avg_cost"] * (1 + plan["stop_loss_pct"])
            if float(price) >= stop:
                out.append({"symbol": sym, "price": float(price), "stop": stop, "avg_cost": p["avg_cost"], "side": "COVER"})
            continue
        stop = (stops or {}).get(sym, {}).get("stop") or p["avg_cost"] * (1 - plan["stop_loss_pct"])
        if float(price) <= stop:
            out.append({"symbol": sym, "price": float(price), "stop": stop, "avg_cost": p["avg_cost"], "side": "SELL"})
    return out


def fill_price(quote_price: float, side: str, instrument_type: str | None, rules: dict) -> tuple[float, float]:
    """Simulated execution price: quote plus half-spread and slippage, against you."""
    table = rules["fill_model_bps"]
    bps = float(table.get(instrument_type or "", table["default"]))
    sign = 1 if side == "BUY" else -1
    return quote_price * (1 + sign * bps / 10_000), bps


# ------------------------------------------------------------------ options (long calls/puts only)
def options_value(ctx: Context) -> float:
    return sum(p.get("value", p["cost_basis"]) for s, p in ctx.positions.items() if " " in s)


def evaluate_option(intent: Intent, ctx: Context, oq: dict | None) -> Result:
    """Rules for buying or closing a call/put. `ctx.quote` is the underlying's quote; `oq` the option quote."""
    plan = ctx.plan
    side = intent.side.upper()
    held = ctx.positions.get(intent.symbol)
    protective = intent.trigger in PROTECTIVE_TRIGGERS
    cap_pct = float(plan.get("options_max_premium_pct", 0) or 0)
    user = intent.trigger in USER_TRIGGERS and bool(intent.qty)
    checks = [Check("Paper money only", True, "Simulated option order at a model price; no broker is contacted.")]
    if side == "BUY" and user:
        checks.append(Check("Option available", oq is not None and oq.get("ask", 0) > 0,
                            "Options exist for US stocks and ETFs only (not crypto)." if not oq else
                            f"{oq['symbol']}: ask ${oq['ask']:.2f} per share, {oq['days_to_expiry']} days to expiration."))
    elif side == "BUY":
        checks.append(Check("Options allowed by plan", cap_pct > 0,
                            f"Buying calls/puts needs Robinhood options Level 2. This plan allows up to {cap_pct:.0%} "
                            f"of equity per options trade." if cap_pct else "This plan doesn't trade options."))
        checks.append(Check("Option available", oq is not None and oq.get("ask", 0) > 0,
                            "Options exist for US stocks and ETFs only (not crypto)." if not oq else
                            f"{oq['symbol']}: ask ${oq['ask']:.2f} per share, {oq['days_to_expiry']} days to expiration."))
        if oq:
            checks.append(Check("Expiration window", 7 <= oq["days_to_expiry"] <= 60,
                                f"{oq['days_to_expiry']} days to expiration (allowed 7-60; very short-dated options "
                                "decay fastest)."))
    elif side == "SELL":
        checks.append(Check("Must own the contract to sell it", bool(held),
                            "Selling (writing) options isn't simulated; only closing ones you bought." if not held
                            else f"You hold {held['qty']:.0f} contract(s)."))
    checks.append(Check("Market hours", ctx.market_open, "Options trade only during the regular session (9:30-4:00 ET)."))
    if ctx.market_open:
        checks.append(_quote_fresh(ctx))
    if protective or intent.trigger in USER_TRIGGERS:
        checks.append(Check("Daily trade limit", True, "Protective exits and your own orders don't use the bot's limit."))
    else:
        cap = int(plan["max_trades_per_day"])
        checks.append(Check("Daily trade limit", ctx.trades_today < cap, f"{ctx.trades_today} of {cap} bot trades used today."))
    notional = qty = 0.0
    if side == "BUY" and user and oq and oq.get("ask", 0) > 0:
        contracts = int(intent.qty)
        cost = contracts * oq["ask"] * 100
        power = buying_power(ctx)
        checks.append(Check("Buying power", contracts >= 1 and cost <= power + 0.005,
                            f"{contracts} contract(s) x ${oq['ask']:.2f} x 100 = ${cost:,.2f}; ${power:,.2f} available."))
        qty, notional = float(contracts), round(cost, 2)
    elif side == "BUY" and oq and oq.get("ask", 0) > 0:
        if ctx.day_open_equity:
            floor = ctx.day_open_equity * (1 - plan["max_daily_loss_pct"])
            checks.append(Check("Daily loss breaker", ctx.equity > floor, f"Equity ${ctx.equity:,.2f} vs. breaker ${floor:,.2f}."))
        if intent.trigger == "model":
            checks.append(Check("Confidence bar", intent.confidence >= plan["min_confidence"],
                                f"Model confidence {intent.confidence:.0%} vs. plan minimum {plan['min_confidence']:.0%}."))
        per_contract = oq["ask"] * 100
        budget = max(0.0, min(cap_pct * ctx.equity, 2 * cap_pct * ctx.equity - options_value(ctx), buying_power(ctx)))
        contracts = int(budget // per_contract) if per_contract > 0 else 0
        checks.append(Check("Can afford a whole contract", contracts >= 1,
                            f"One contract costs ${per_contract:,.2f} (premium ${oq['ask']:.2f} x 100 shares; options "
                            f"can't be bought in fractions). Budget for this trade: ${budget:,.2f}."))
        qty, notional = float(contracts), round(contracts * per_contract, 2)
    elif side == "SELL" and held:
        qty = held["qty"]
        notional = round(qty * (oq["bid"] if oq else 0) * 100, 2)
    failed = [c for c in checks if not c.passed]
    if failed:
        return Result("REJECTED", "Blocked: " + "; ".join(c.name for c in failed), 0.0, 0.0, checks)
    return Result("APPROVED", f"{side} {intent.symbol} approved", notional, qty, checks)


# ------------------------------------------------------------------ short selling (margin accounts)
def evaluate_short(intent: Intent, ctx: Context) -> Result:
    plan, frac = ctx.plan, ctx.rules["fractional"]
    mcfg = ctx.rules["margin"]
    side = intent.side.upper()
    q = ctx.quote or {}
    price = float(q.get("price") or 0)
    held = ctx.positions.get(intent.symbol)
    protective = intent.trigger in PROTECTIVE_TRIGGERS
    user = intent.trigger in USER_TRIGGERS
    checks = [Check("Paper money only", True, "Simulated order; no broker is contacted.")]
    if side == "SHORT":
        m = ctx.margin
        checks.append(Check("Margin account", m is not None,
                            "Short selling needs a margin account (Robinhood Gold)." if m is None else "Margin account."))
        if m is not None:
            checks.append(Check("$2,000 minimum equity", m["can_borrow"],
                                f"Equity ${ctx.equity:,.2f}; borrowing and shorting need at least "
                                f"${mcfg['min_equity_to_borrow']:,.0f}."))
        if not user:
            checks.append(Check("Plan allows shorting", bool(plan.get("allow_short")),
                                "This plan allows short selling." if plan.get("allow_short") else
                                "This plan doesn't short (only Aggressive does)."))
        checks.append(Check("Shortable stock", q.get("instrument_type") in ("EQUITY", "ETF") and price >= mcfg["short_min_price"],
                            f"{q.get('instrument_type') or 'unknown'} at ${price:,.2f}; shorts need a US stock/ETF at "
                            f"${mcfg['short_min_price']:.0f}+ (crypto and options can't be shorted here)."))
        if held and held["qty"] > 0:
            checks.append(Check("No long position", False, "You own it; sell it before shorting."))
    else:
        checks.append(Check("Must be short to cover", bool(held and held["qty"] < 0),
                            "You don't have a short position here." if not (held and held["qty"] < 0)
                            else f"You're short {-held['qty']:.6f} shares."))
    checks.append(Check("Market hours", ctx.market_open, "Shorts and covers trade only in the regular session."))
    if ctx.market_open:
        checks.append(_quote_fresh(ctx))
    if protective or user:
        checks.append(Check("Daily trade limit", True, "Protective exits and your own orders don't use the bot's limit."))
    else:
        cap = int(plan["max_trades_per_day"])
        checks.append(Check("Daily trade limit", ctx.trades_today < cap, f"{ctx.trades_today} of {cap} bot trades used today."))
    notional = qty = 0.0
    if side == "SHORT" and price > 0:
        if intent.trigger == "model":
            checks.append(Check("Confidence bar", intent.confidence >= plan["min_confidence"],
                                f"Model confidence {intent.confidence:.0%} vs. plan minimum {plan['min_confidence']:.0%}."))
        room = plan["max_position_pct"] * ctx.equity - position_value(ctx, intent.symbol)
        want = (intent.amount or (intent.qty or 0) * price) if user else room
        power = (ctx.margin or {}).get("short_power", 0.0)
        notional = floor_cents(min(want, power)) if user else floor_cents(min(room, power))
        if user:
            checks.append(Check("Short buying power", want <= power + 0.005,
                                f"Short ${want:,.2f} vs. ${power:,.2f} of short buying power."))
        else:
            checks.append(Check("Position size limit", room >= frac["min_order_dollars"],
                                f"Plan allows {plan['max_position_pct']:.0%} of equity per position (${max(room, 0):,.2f} left)."))
        checks.append(Check("Minimum order $1", notional >= frac["min_order_dollars"], f"Order size ${notional:,.2f}."))
        qty = floor_qty_(notional / price, frac["qty_decimals"]) if price else 0.0
    elif side == "COVER" and held and held["qty"] < 0:
        qty = -held["qty"] if not intent.qty else min(intent.qty, -held["qty"])
        notional = round(qty * price, 2)
    failed = [c for c in checks if not c.passed]
    if failed:
        return Result("REJECTED", "Blocked: " + "; ".join(c.name for c in failed), 0.0, 0.0, checks)
    return Result("APPROVED", f"{side} {intent.symbol} approved", notional, qty, checks)


def floor_qty_(x: float, decimals: int) -> float:
    from .ledger import floor_qty
    return floor_qty(x, decimals)


# ------------------------------------------------------------------ futures
def evaluate_future(intent: Intent, ctx: Context, fq: dict | None) -> Result:
    from . import futures
    plan = ctx.plan
    side = intent.side.upper()
    sp = futures.spec(intent.symbol)
    held = ctx.positions.get(intent.symbol)
    protective = intent.trigger in PROTECTIVE_TRIGGERS
    user = intent.trigger in USER_TRIGGERS
    opening = side in ("BUY", "SHORT")
    checks = [Check("Paper money only", True, "Simulated futures order; no broker is contacted.")]
    checks.append(Check("Contract available", sp is not None and bool(fq and fq.get("price")),
                        f"{intent.symbol}: {sp['name']}" if sp else "Not a futures contract this simulator offers."))
    if sp is None or not fq or not fq.get("price"):
        return Result("REJECTED", "Blocked: Contract available", checks=checks)
    price = float(fq["price"])
    cap_pct = float(plan.get("futures_max_margin_pct", 0) or 0)
    if opening and not user:
        checks.append(Check("Plan allows futures", cap_pct > 0,
                            f"This plan may use up to {cap_pct:.0%} of equity as futures margin." if cap_pct else
                            "This plan doesn't trade futures (only Aggressive does)."))
    if opening and held and (held["qty"] > 0) != (side == "BUY"):
        checks.append(Check("One direction at a time", False, "Close the opposite position first."))
    if not opening:
        want_long = side == "SELL"
        ok = bool(held) and (held["qty"] > 0) == want_long
        checks.append(Check("Position to close", ok, "Nothing to close in that direction." if not ok else
                            f"{abs(held['qty']):.0f} contract(s) {'long' if held['qty'] > 0 else 'short'}."))
    checks.append(Check("Futures session", futures.session_open(ctx.now),
                        "CME futures trade Sunday 6 pm to Friday 5 pm ET, with a 5-6 pm daily break."))
    checks.append(_quote_fresh(ctx))
    if protective or user:
        checks.append(Check("Daily trade limit", True, "Protective exits and your own orders don't use the bot's limit."))
    else:
        cap = int(plan["max_trades_per_day"])
        checks.append(Check("Daily trade limit", ctx.trades_today < cap, f"{ctx.trades_today} of {cap} bot trades used today."))
    contracts = 0
    if opening:
        in_use = futures.margin_in_use(ctx.positions)
        avail = max(0.0, (ctx.margin["buying_power_cash_only"] if ctx.margin else ctx.cash) - in_use)
        if intent.trigger == "model":
            checks.append(Check("Confidence bar", intent.confidence >= plan["min_confidence"],
                                f"Model confidence {intent.confidence:.0%} vs. plan minimum {plan['min_confidence']:.0%}."))
            budget = min(cap_pct * ctx.equity - in_use, avail)
            contracts = int(max(0.0, budget) // sp["initial_margin"])
        else:
            contracts = int(intent.qty or 1)
            budget = avail
        need = contracts * sp["initial_margin"]
        notional = contracts * price * sp["multiplier"]
        checks.append(Check("Margin for whole contracts", contracts >= 1 and need <= avail + 0.005,
                            f"Each {intent.symbol} needs ~${sp['initial_margin']:,.0f} margin and controls "
                            f"${price * sp['multiplier']:,.0f} (${sp['multiplier']:g} per point). "
                            f"{contracts} contract(s) need ${need:,.0f}; ${avail:,.0f} available."))
        if ctx.day_open_equity and not user:
            floor = ctx.day_open_equity * (1 - plan["max_daily_loss_pct"])
            checks.append(Check("Daily loss breaker", ctx.equity > floor, f"Equity ${ctx.equity:,.2f} vs. breaker ${floor:,.2f}."))
    else:
        contracts = int(abs(held["qty"])) if held else 0
        if intent.qty and held:
            contracts = min(int(intent.qty), contracts)
        notional = contracts * price * sp["multiplier"]
    failed = [c for c in checks if not c.passed]
    if failed:
        return Result("REJECTED", "Blocked: " + "; ".join(c.name for c in failed), 0.0, 0.0, checks)
    return Result("APPROVED", f"{side} {contracts} {intent.symbol} approved", round(notional, 2), float(contracts), checks)


# ------------------------------------------------------------------ Hyperliquid perps (simulated)
def evaluate_perp(intent: Intent, ctx: Context, pq: dict | None, leverage: float = 1.0) -> Result:
    """BUY opens/adds a long, SHORT opens/adds a short, SELL/COVER reduce them (intent.fraction of the position).
    Model buys are sized from intent.size_pct of equity as margin; your own orders from intent.amount (notional)."""
    from . import futures, perps
    hl = ctx.rules["hyperliquid"]
    plan = ctx.plan
    side = intent.side.upper()
    held = ctx.positions.get(intent.symbol)
    protective = intent.trigger in PROTECTIVE_TRIGGERS
    user = intent.trigger in USER_TRIGGERS
    opening = side in ("BUY", "SHORT")
    checks = [Check("Paper money only", True, "Simulated Hyperliquid perp; no wallet, key or order reaches Hyperliquid.")]
    price = float((pq or {}).get("price") or 0)
    checks.append(Check("Market available", price > 0, f"{intent.symbol} perp at ${price:,.6g}." if price
                        else "Hyperliquid doesn't list this perp right now, or its price is unavailable."))
    if not price:
        return Result("REJECTED", "Blocked: Market available", checks=checks)
    if pq.get("quote_ts"):
        age = (ctx.now - datetime.fromisoformat(pq["quote_ts"])).total_seconds() / 60
        checks.append(Check("Fresh price quote", age <= hl["max_quote_age_minutes"],
                            f"Quote is {age:.0f} min old (limit {hl['max_quote_age_minutes']} min)."))
    if opening and held and (held["qty"] > 0) != (side == "BUY"):
        checks.append(Check("One direction at a time", False, "Close the opposite position first."))
    if not opening:
        want_long = side == "SELL"
        ok = bool(held) and (held["qty"] > 0) == want_long
        checks.append(Check("Position to close", ok, "Nothing to close in that direction." if not ok else
                            f"{abs(held['qty']):g} {perps.coin(intent.symbol)} {'long' if held['qty'] > 0 else 'short'}."))
    if protective or user:
        checks.append(Check("Daily trade limit", True, "Protective exits and your own orders don't use the bot's limit."))
    else:
        cap = int(plan["max_trades_per_day"])
        checks.append(Check("Daily trade limit", ctx.trades_today < cap, f"{ctx.trades_today} of {cap} bot trades used today."))
    dec = pq.get("sz_decimals")
    if opening:
        max_lev = min(hl["max_leverage"], float(pq.get("max_leverage") or 1))
        checks.append(Check("Leverage allowed", 1 <= leverage <= max_lev,
                            f"{leverage:g}x requested; this simulator allows up to {max_lev:g}x on {perps.coin(intent.symbol)}."))
        in_use = perps.margin_in_use(ctx.positions) + futures.margin_in_use(ctx.positions)
        avail = max(0.0, ctx.cash - in_use)
        if intent.trigger == "model":
            checks.append(Check("Confidence bar", intent.confidence >= plan["min_confidence"],
                                f"Model confidence {intent.confidence:.0%} vs. plan minimum {plan['min_confidence']:.0%}."))
            held_margin = (held or {}).get("margin") or 0.0
            margin = min(float(intent.size_pct or 0) * ctx.equity, plan["max_position_pct"] * ctx.equity - held_margin, avail)
            notional = max(0.0, margin) * leverage
        else:
            notional = float(intent.amount or 0) or float(intent.qty or 0) * price
        qty = perps.floor_size(notional / price, dec)
        notional = qty * price
        need = notional / max(leverage, 1e-9)
        checks.append(Check("Margin available", need <= avail + 0.005,
                            f"${notional:,.2f} at {leverage:g}x needs ${need:,.2f} margin; ${avail:,.2f} of cash is free."))
        checks.append(Check("Minimum order", notional >= hl["min_order_usd"],
                            f"${notional:,.2f}; Hyperliquid's minimum is ${hl['min_order_usd']:g}."))
        if ctx.day_open_equity and not user:
            floor = ctx.day_open_equity * (1 - plan["max_daily_loss_pct"])
            checks.append(Check("Daily loss breaker", ctx.equity > floor, f"Equity ${ctx.equity:,.2f} vs. breaker ${floor:,.2f}."))
    else:
        whole = abs(held["qty"]) if held else 0.0
        qty = whole if intent.fraction >= 1 else perps.floor_size(whole * intent.fraction, dec)
        if intent.qty and held:
            qty = min(perps.floor_size(intent.qty, dec), whole)
        notional = qty * price
        if qty < whole - EPS_QTY:
            checks.append(Check("Minimum order", notional >= hl["min_order_usd"],
                                f"${notional:,.2f}; Hyperliquid's minimum is ${hl['min_order_usd']:g} (closing all of it is always allowed)."))
    failed = [c for c in checks if not c.passed]
    if failed:
        return Result("REJECTED", "Blocked: " + "; ".join(c.name for c in failed), 0.0, 0.0, checks)
    return Result("APPROVED", f"{side} {qty:g} {intent.symbol} approved", round(notional, 2), qty, checks)


EPS_QTY = 1e-9
