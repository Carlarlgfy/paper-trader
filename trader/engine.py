"""Order placement: build the rules context, evaluate, and fill through the paper broker.

PaperBroker is the only execution path. A future Robinhood adapter must live in a
separate, gated service (see Roadmap v2, M7); nothing here can reach a real broker.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from . import config, futures, ledger, margin, market_calendar, options, perps, plans, rules


def active_experiment(con: sqlite3.Connection) -> dict | None:
    r = con.execute("SELECT * FROM experiments WHERE status='active' ORDER BY id DESC LIMIT 1").fetchone()
    return dict(r) if r else None


_last_dial: dict[int, float] = {}


def active_plan(con: sqlite3.Connection, exp: dict) -> dict:
    """The plan in force. For Auto, the risk dial is recalculated now from the goal gap and time left."""
    plan = plans.load_version(con, exp.get("plan_version_id"))
    if not plan:
        raise RuntimeError("Active experiment has no plan selected")
    if plan.get("template") == "auto":
        from . import goals
        pf = ledger.portfolio(con, exp["id"])
        goal = goals.metrics(exp["starting_equity"], pf["equity"], exp["target_value"], exp["target_date"],
                             exp["created_at"], [])
        live = plans.build("auto", plans.overrides_of(plan), goal)
        plan.update(params=live["params"], risk_level=live["risk_level"], risk_reason=live["risk_reason"])
        prev = _last_dial.get(exp["id"])
        if prev is None or abs(prev - live["risk_level"]) >= 0.05:
            _last_dial[exp["id"]] = live["risk_level"]
            if prev is not None:
                from . import db
                db.event(con, "INFO", "RISK_DIAL", f"Risk dial {prev * 100:.0f} -> {live['risk_level'] * 100:.0f}",
                         {"reason": live["risk_reason"], "params": live["params"]}, exp["id"])
    limit = config.cfg().get("daily_trade_limit")
    if limit and not plans.overrides_of(plan).get("max_trades_per_day"):
        # Your daily cap on bot trades applies to every strategy, unless this portfolio set its own cap.
        plan["params"] = {**plan["params"], "max_trades_per_day": int(limit)}
    return plan


def build_context(con: sqlite3.Connection, exp: dict, plan: dict, quote: dict | None,
                  now: datetime | None = None) -> rules.Context:
    now = now or config.now_utc()
    today = market_calendar.market_date(now)
    pf = ledger.portfolio(con, exp["id"], today)
    positions = {p["symbol"]: p for p in pf["positions"]}
    return rules.Context(
        now=now, market_open=market_calendar.is_open(now), quote=quote,
        account_mode=exp["account_mode"], cash=pf["cash"], settled_cash=pf["settled_cash"],
        equity=pf["equity"], day_open_equity=ledger.day_open_equity(con, exp["id"], today),
        trades_today=ledger.filled_trades_today(con, exp["id"], today),
        positions=positions, plan=plan["params"], rules=config.rules(),
        margin=margin.summary(pf["cash"], pf["positions"], pf["equity"]) if exp["account_mode"] == "margin" else None,
    )


def place(con: sqlite3.Connection, exp: dict, plan: dict, intent: rules.Intent, quote: dict | None,
          cycle_id: str | None = None, decision_id: int | None = None, reason: str = "",
          order_id: int | None = None) -> dict:
    """Evaluate an intent and record the order (FILLED, QUEUED or REJECTED).
    With `order_id`, a resting order (limit/stop) that just triggered is filled in place."""
    ctx = build_context(con, exp, plan, quote)
    result = rules.evaluate(intent, ctx)
    if order_id and result.status == "QUEUED":
        result.status = "REJECTED"
        result.message = "Triggered while the market was closed"
    now = config.now_iso()
    if order_id:
        con.execute("UPDATE orders SET qty=?, notional=?, status=?, quote_price=?, quote_ts=?, checks_json=?, "
                    "triggered_at=COALESCE(triggered_at, ?) WHERE id=?",
                    (result.qty, result.notional, result.status, (quote or {}).get("price"),
                     (quote or {}).get("quote_ts"), json.dumps(result.to_dict()), now, order_id))
        if result.status == "REJECTED":
            con.execute("UPDATE orders SET reason=reason || ' | ' || ? WHERE id=?", (result.message, order_id))
    else:
        cur = con.execute(
            "INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,plan_version_id,"
            "decision_id,trigger,quote_price,quote_ts,checks_json,order_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cycle_id or "", now, intent.symbol, intent.side, result.qty, (quote or {}).get("price") or 0.0,
             result.notional, result.status, reason or result.message, exp["id"], plan["id"], decision_id,
             intent.trigger, (quote or {}).get("price"), (quote or {}).get("quote_ts"),
             json.dumps(result.to_dict()), "market"),
        )
        order_id = cur.lastrowid
    order = {"id": order_id, "status": result.status, "message": result.message, "rules": result.to_dict()}
    if result.status == "APPROVED":
        order.update(_fill(con, exp, order_id, intent.side, intent.symbol, result.notional, result.qty, quote))
    return order


def _fill(con: sqlite3.Connection, exp: dict, order_id: int, side: str, symbol: str,
          notional: float, qty: float, quote: dict) -> dict:
    rulebook = config.rules()
    price, bps = rules.fill_price(float(quote["price"]), side, quote.get("instrument_type"), rulebook)
    realized = None
    days = (rulebook["crypto"]["settlement_trading_days"] if quote.get("instrument_type") == "CRYPTOCURRENCY"
            else rulebook["settlement_trading_days"])
    settles_on = market_calendar.add_trading_days(market_calendar.market_date(), days)
    if days == 0:
        settles_on = market_calendar.market_date()
    if side == "BUY":
        qty = ledger.apply_buy(con, exp["id"], symbol, notional, price, order_id,
                               rulebook["fractional"]["qty_decimals"])
    elif side == "SHORT":
        price, bps = rules.fill_price(float(quote["price"]), "SELL", quote.get("instrument_type"), rulebook)
        notional = ledger.apply_short(con, exp["id"], symbol, qty, price, order_id, settles_on)
    elif side == "COVER":
        price, bps = rules.fill_price(float(quote["price"]), "BUY", quote.get("instrument_type"), rulebook)
        out = ledger.apply_cover(con, exp["id"], symbol, qty, price, order_id)
        notional, realized = out["cost"], out["realized_pnl"]
    else:
        out = ledger.apply_sell(con, exp["id"], symbol, qty, price, order_id, settles_on)
        notional, realized = out["proceeds"], out["realized_pnl"]
    con.execute(
        "UPDATE orders SET status='FILLED', qty=?, price=?, notional=?, cost_bps=?, realized_pnl=?, "
        "filled_at=?, settles_on=? WHERE id=?",
        (qty, price, notional, bps, realized, config.now_iso(), settles_on.isoformat(), order_id),
    )
    pf = ledger.portfolio(con, exp["id"])
    ledger.snapshot(con, exp["id"], pf, f"fill:{order_id}")
    return {"status": "FILLED", "qty": qty, "price": price, "notional": notional,
            "realized_pnl": realized, "cost_bps": bps, "message": f"FILLED: paper {side} {qty:.6f} {symbol} @ ${price:,.4f}"}


def process_queued(con: sqlite3.Connection, exp: dict, plan: dict, quotes: dict) -> list[dict]:
    """At the open, re-check queued orders against current rules and fill or reject them."""
    out = []
    for o in con.execute("SELECT * FROM orders WHERE experiment_id=? AND status='QUEUED' ORDER BY id",
                         (exp["id"],)).fetchall():
        quote = quotes.get(o["symbol"])
        ctx = build_context(con, exp, plan, quote)
        intent = rules.Intent(o["side"], o["symbol"], "manual" if o["trigger"] == "manual" else o["trigger"],
                              confidence=1.0 if o["trigger"] != "model" else _decision_confidence(con, o["decision_id"]))
        result = rules.evaluate(intent, ctx)
        con.execute("UPDATE orders SET checks_json=?, quote_price=?, quote_ts=? WHERE id=?",
                    (json.dumps(result.to_dict()), (quote or {}).get("price"), (quote or {}).get("quote_ts"), o["id"]))
        if result.status == "APPROVED":
            out.append({"id": o["id"], **_fill(con, exp, o["id"], o["side"], o["symbol"], result.notional, result.qty, quote)})
        elif result.status == "REJECTED":
            con.execute("UPDATE orders SET status='REJECTED', reason=? WHERE id=?",
                        ("At the open: " + result.message, o["id"]))
            out.append({"id": o["id"], "status": "REJECTED", "message": result.message})
    return out


def _decision_confidence(con: sqlite3.Connection, decision_id: int | None) -> float:
    if not decision_id:
        return 0.0
    r = con.execute("SELECT confidence FROM decisions WHERE id=?", (decision_id,)).fetchone()
    return float(r["confidence"]) if r else 0.0


def run_protective_exits(con: sqlite3.Connection, exp: dict, plan: dict, quotes: dict) -> list[dict]:
    """Deterministic stop-losses. No model involved."""
    from . import discipline
    if plan.get("template") == "one_shot":
        return []  # the one-shot plan holds through drops by design
    pos = {s: p for s, p in ledger.positions(con, exp["id"]).items() if not options.is_option(s)}
    stops = discipline.stop_levels(con, exp["id"], pos, plan["params"]["stop_loss_pct"])
    out = []
    plain = {s: p for s, p in pos.items() if not perps.is_perp(s)}   # perps have their own exits (run_perp_exits)
    for hit in rules.protective_exits(plain, quotes, plan["params"], stops):
        basis = stops.get(hit["symbol"], {}).get("basis", "")
        if hit["side"] == "COVER":
            reason = (f"Short stop-loss: price ${hit['price']:,.4g} rose above ${hit['stop']:,.4g} ({basis}, "
                      f"${hit['avg_cost']:,.4g})")
        else:
            reason = f"Stop-loss: price ${hit['price']:,.4g} fell below its stop ${hit['stop']:,.4g} ({basis})"
        order = place(con, exp, plan, rules.Intent(hit["side"], hit["symbol"], "stop_loss"), quotes[hit["symbol"]],
                      reason=reason)
        out.append({**hit, "order": order})
    return out


def margin_check(con: sqlite3.Connection, exp: dict, plan: dict, quotes: dict) -> list[dict]:
    """Margin call: if equity falls below maintenance, cover shorts then sell the largest longs until it's met."""
    if exp["account_mode"] != "margin" or not market_calendar.is_open():
        return []
    out = []
    for _ in range(10):
        pf = ledger.portfolio(con, exp["id"])
        m = margin.summary(pf["cash"], pf["positions"], pf["equity"])
        if not m["margin_call"]:
            break
        cands = sorted((p for p in pf["positions"] if not options.is_option(p["symbol"]) and p["symbol"] in quotes),
                       key=lambda p: (p["qty"] > 0, -abs(p["value"])))
        if not cands:
            break
        p = cands[0]
        side = "COVER" if p["qty"] < 0 else "SELL"
        order = place(con, exp, plan, rules.Intent(side, p["symbol"], "margin_call"), quotes[p["symbol"]],
                      reason=f"Margin call: equity ${pf['equity']:,.2f} below the maintenance requirement "
                             f"${m['maintenance_requirement']:,.2f}; the broker closes positions")
        out.append({"symbol": p["symbol"], "side": side, "order": order})
        if order["status"] != "FILLED":
            break
    return out


def accrue_daily(con: sqlite3.Connection, exp: dict) -> list[str]:
    """Charge margin interest and short borrow fees for each calendar day not yet charged (idempotent)."""
    if exp["account_mode"] != "margin":
        return []
    con.execute("CREATE TABLE IF NOT EXISTS margin_accruals (experiment_id INTEGER NOT NULL, day TEXT NOT NULL, "
                "PRIMARY KEY (experiment_id, day))")
    from datetime import timedelta
    today = market_calendar.market_date()
    last = con.execute("SELECT MAX(day) FROM margin_accruals WHERE experiment_id=?", (exp["id"],)).fetchone()[0]
    start = (market_calendar.market_date(datetime.fromisoformat(exp["created_at"])) if not last
             else datetime.fromisoformat(last).date() + timedelta(days=1))
    charged = []
    d = start
    while d < today:
        pf = ledger.portfolio(con, exp["id"])
        short_value = sum(-p["value"] for p in pf["positions"] if p["qty"] < 0)
        interest, fee = margin.daily_charges(pf["cash"], short_value)
        ledger.charge(con, exp["id"], "interest", interest, f"Margin interest {d.isoformat()}")
        ledger.charge(con, exp["id"], "borrow_fee", fee, f"Short borrow fee {d.isoformat()}")
        con.execute("INSERT OR IGNORE INTO margin_accruals(experiment_id, day) VALUES(?,?)", (exp["id"], d.isoformat()))
        charged.append(d.isoformat())
        d += timedelta(days=1)
    return charged


# ------------------------------------------------------------------ options
def place_option(con: sqlite3.Connection, exp: dict, plan: dict, side: str, symbol: str, underlying_quote: dict | None,
                 trigger: str = "model", confidence: float = 0.0, cycle_id: str | None = None,
                 decision_id: int | None = None, reason: str = "", contracts: int | None = None) -> dict:
    """BUY: `symbol` is 'UNDERLYING C' or 'UNDERLYING P' and code picks the contract. SELL: `symbol` is a held contract."""
    oq = None
    if side == "BUY":
        und, right = symbol.split(" ")[0], symbol.split(" ")[-1]
        sp = options.spot(und, underlying_quote)
        if sp and options.optionable(und, underlying_quote):
            symbol = options.choose_contract(und, right, sp)
            oq = options.quote(symbol, sp)
    else:
        sp = options.spot(options.parse(symbol)["underlying"], underlying_quote)
        if sp:
            oq = options.quote(symbol, sp)
    ctx = build_context(con, exp, plan, underlying_quote)
    result = rules.evaluate_option(rules.Intent(side, symbol, trigger, confidence, qty=contracts), ctx, oq)
    per_share = (oq["ask"] if side == "BUY" else oq["bid"]) if oq else 0.0
    cur = con.execute(
        "INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,plan_version_id,"
        "decision_id,trigger,quote_price,quote_ts,checks_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cycle_id or "", config.now_iso(), symbol, side, result.qty, per_share, result.notional, result.status,
         reason or result.message, exp["id"], plan["id"], decision_id, trigger, oq["mid"] if oq else None,
         oq["quote_ts"] if oq else None, json.dumps({**result.to_dict(), "option_quote": oq})),
    )
    order_id = cur.lastrowid
    order = {"id": order_id, "status": result.status, "message": result.message, "rules": result.to_dict(),
             "symbol": symbol, "option_quote": oq}
    if result.status == "APPROVED":
        order.update(_fill_option(con, exp, order_id, side, symbol, result.qty, oq, underlying_quote))
    return order


def _fill_option(con, exp, order_id, side, symbol, contracts, oq, underlying_quote) -> dict:
    per_share = oq["ask"] if side == "BUY" else oq["bid"]
    settles_on = market_calendar.add_trading_days(market_calendar.market_date(), config.rules()["settlement_trading_days"])
    realized = None
    if side == "BUY":
        notional = round(contracts * per_share * options.MULTIPLIER, 2)
        ledger.apply_buy(con, exp["id"], symbol, notional, per_share * options.MULTIPLIER, order_id, 0)
    else:
        out = ledger.apply_sell(con, exp["id"], symbol, contracts, per_share * options.MULTIPLIER, order_id, settles_on)
        notional, realized = out["proceeds"], out["realized_pnl"]
    fee = round(options.fee_per_contract(symbol) * contracts, 2)
    ledger.charge(con, exp["id"], "fee", fee, f"Options fees ({contracts:.0f} contract(s))")
    spread_bps = abs(per_share - oq["mid"]) / oq["mid"] * 10_000 if oq["mid"] else 0.0
    con.execute("UPDATE orders SET status='FILLED', qty=?, price=?, notional=?, cost_bps=?, realized_pnl=?, filled_at=?, "
                "settles_on=? WHERE id=?", (contracts, per_share, notional, round(spread_bps, 1), realized,
                                            config.now_iso(), settles_on.isoformat(), order_id))
    options.mark_positions(con, [symbol], {options.data_symbol(oq["underlying"]): underlying_quote or
                                           {"price": oq["spot"] / ((options.index_spec(oq["underlying"]) or {}).get("scale", 1.0))}})
    ledger.snapshot(con, exp["id"], ledger.portfolio(con, exp["id"]), f"fill:{order_id}")
    return {"status": "FILLED", "qty": contracts, "price": per_share, "notional": notional, "realized_pnl": realized,
            "message": f"FILLED: paper {side} {contracts:.0f} x {options.describe(symbol)} @ ${per_share:.2f}/share "
                       f"(${per_share * 100:,.2f} per contract)"}


def run_option_exits(con: sqlite3.Connection, exp: dict, plan: dict, underlying_quotes: dict) -> list[dict]:
    """Deterministic option exits: -50% stop, +100% take-profit, close the day before expiration, settle expired."""
    out = []
    today = market_calendar.market_date()
    for sym, pos in ledger.positions(con, exp["id"]).items():
        if not options.is_option(sym):
            continue
        p = options.parse(sym)
        uq0 = underlying_quotes.get(options.data_symbol(p["underlying"]))
        sp0 = options.spot(p["underlying"], uq0)
        uq = {**uq0, "price": sp0} if uq0 and sp0 else None
        if p["expiry"] < today or (p["expiry"] == today and not market_calendar.is_open()
                                   and market_calendar.session(today) and config.now_utc() >= market_calendar.session(today)[1]):
            spot = float(uq["price"]) if uq and uq.get("price") else None
            intrinsic = 0.0 if spot is None else (max(0.0, spot - p["strike"]) if p["right"] == "C" else max(0.0, p["strike"] - spot))
            cur = con.execute("INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,"
                              "plan_version_id,trigger) VALUES('',?,?,?,?,?,?,?,?,?,?,?)",
                              (config.now_iso(), sym, "SELL", pos["qty"], intrinsic, 0, "PENDING",
                               "Expired: settled at intrinsic value" if intrinsic else "Expired worthless",
                               exp["id"], plan["id"], "expiration"))
            res = ledger.apply_sell(con, exp["id"], sym, pos["qty"], intrinsic * 100, cur.lastrowid, today)
            con.execute("UPDATE orders SET status='FILLED', notional=?, realized_pnl=?, filled_at=?, settles_on=? WHERE id=?",
                        (res["proceeds"], res["realized_pnl"], config.now_iso(), today.isoformat(), cur.lastrowid))
            out.append({"symbol": sym, "reason": "expiration", "realized_pnl": res["realized_pnl"]})
            continue
        if not market_calendar.is_open() or not uq or not uq.get("price"):
            continue
        oq = options.quote(sym, float(uq["price"]))
        value, cost = oq["bid"] * 100 * pos["qty"], pos["cost_basis"]
        change = value / cost - 1 if cost else 0.0
        reason = None
        if market_calendar.next_trading_day(today) >= p["expiry"]:
            reason = "Closing before expiration (Robinhood closes expiring positions to avoid exercise)"
        elif change <= -0.5:
            reason = f"Option stop: down {change:.0%} from the premium paid"
        elif change >= 1.0:
            reason = f"Take profit: option up {change:+.0%}"
        if reason:
            order = place_option(con, exp, plan, "SELL", sym, uq, "stop_loss", reason=reason)
            out.append({"symbol": sym, "reason": reason, "order": order})
    return out


# ------------------------------------------------------------------ futures
def place_future(con: sqlite3.Connection, exp: dict, plan: dict, side: str, symbol: str, fq: dict | None,
                 trigger: str = "model", confidence: float = 0.0, cycle_id: str | None = None,
                 decision_id: int | None = None, reason: str = "", contracts: int | None = None) -> dict:
    """side: BUY (open/add long), SHORT (open/add short), SELL (close long), COVER (close short)."""
    ctx = build_context(con, exp, plan, fq)
    result = rules.evaluate_future(rules.Intent(side, symbol, trigger, confidence, qty=contracts), ctx, fq)
    price = float((fq or {}).get("price") or 0)
    cur = con.execute(
        "INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,plan_version_id,"
        "decision_id,trigger,quote_price,quote_ts,checks_json,order_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'market')",
        (cycle_id or "", config.now_iso(), symbol, side, result.qty, price, result.notional, result.status,
         reason or result.message, exp["id"], plan["id"], decision_id, trigger, price or None,
         (fq or {}).get("quote_ts"), json.dumps(result.to_dict())))
    order_id = cur.lastrowid
    order = {"id": order_id, "status": result.status, "message": result.message, "rules": result.to_dict(), "symbol": symbol}
    if result.status != "APPROVED":
        return order
    n = int(result.qty)
    buying = side in ("BUY", "COVER")
    tick = futures.spec(symbol).get("tick", 0.0)
    fill = price + tick if buying else price - tick  # one tick of slippage
    fees = round(futures.fee_per_side(symbol) * n, 2)
    ledger.charge(con, exp["id"], "fee", fees, f"Futures commission + exchange fees ({n} x {symbol})")
    realized = None
    if side in ("BUY", "SHORT"):
        futures.open_position(con, exp["id"], symbol, n if side == "BUY" else -n, fill, order_id)
    else:
        realized = futures.close_position(con, exp["id"], symbol, n, fill, order_id)
    con.execute("UPDATE orders SET status='FILLED', price=?, realized_pnl=?, filled_at=?, cost_bps=? WHERE id=?",
                (fill, realized, config.now_iso(), round(tick / price * 10_000, 2) if price else 0, order_id))
    ledger.upsert_marks(con, {symbol: {**fq, "price": price}})
    ledger.snapshot(con, exp["id"], ledger.portfolio(con, exp["id"]), f"fill:{order_id}")
    sp = futures.spec(symbol)
    verb = {"BUY": "Bought", "SHORT": "Sold short", "SELL": "Sold (closed)", "COVER": "Bought back (closed)"}[side]
    order.update(status="FILLED", qty=n, price=fill, realized_pnl=realized,
                 message=f"FILLED: {verb} {n} {symbol} ({sp['name']}) @ {fill:,.2f}; fees ${fees:.2f}"
                         + (f"; realized ${realized:,.2f}" if realized is not None else ""))
    return order


def run_future_exits(con: sqlite3.Connection, exp: dict, plan: dict, fquotes: dict) -> list[dict]:
    """Close a futures position that has lost half its initial margin; futures margin call if equity < maintenance."""
    out = []
    cfg = config.rules()["futures"]
    pos = {s: p for s, p in ledger.positions(con, exp["id"]).items() if futures.is_future(s)}
    for sym, p in pos.items():
        q = fquotes.get(sym)
        if not q:
            continue
        sp = futures.spec(sym)
        pnl = futures.unrealized(sym, p["qty"], p["avg_cost"], float(q["price"]))
        if pnl <= -cfg["stop_margin_loss_pct"] * sp["initial_margin"] * abs(p["qty"]):
            side = "SELL" if p["qty"] > 0 else "COVER"
            order = place_future(con, exp, plan, side, sym, q, "stop_loss",
                                 reason=f"Futures stop: loss ${-pnl:,.0f} reached half the margin")
            out.append({"symbol": sym, "reason": "stop", "order": order})
    pf = ledger.portfolio(con, exp["id"])
    held = {p["symbol"]: p for p in pf["positions"] if futures.is_future(p["symbol"])}
    maint = cfg["maintenance_ratio"] * futures.margin_in_use(held)
    if held and pf["equity"] < maint:
        sym, p = max(held.items(), key=lambda kv: futures.spec(kv[0])["initial_margin"] * abs(kv[1]["qty"]))
        if sym in fquotes:
            order = place_future(con, exp, plan, "SELL" if p["qty"] > 0 else "COVER", sym, fquotes[sym], "margin_call",
                                 reason=f"Futures margin call: equity ${pf['equity']:,.0f} below maintenance ${maint:,.0f}")
            out.append({"symbol": sym, "reason": "margin_call", "order": order})
    return out


# ------------------------------------------------------------------ Hyperliquid perps (simulated)
def place_perp(con: sqlite3.Connection, exp: dict, plan: dict, side: str, symbol: str, pq: dict | None,
               trigger: str = "model", confidence: float = 0.0, cycle_id: str | None = None,
               decision_id: int | None = None, reason: str = "", fraction: float = 1.0,
               size_pct: float | None = None, amount: float | None = None, qty: float | None = None,
               leverage: float | None = None) -> dict:
    """side: BUY (open/add long), SHORT (open/add short), SELL (reduce/close long), COVER (reduce/close short).
    Fills like a market order: at the real ask (buying) or bid (selling), plus Hyperliquid's taker fee."""
    symbol = perps.symbol_for(symbol)
    hl = config.rules()["hyperliquid"]
    held_lev = (perps.meta(con, exp["id"]).get(symbol) or {}).get("leverage")
    lev = float(held_lev or leverage or hl["bot_leverage"])
    ctx = build_context(con, exp, plan, pq)
    result = rules.evaluate_perp(rules.Intent(side, symbol, trigger, confidence, fraction, amount=amount,
                                              size_pct=size_pct, qty=qty), ctx, pq, lev)
    price = float((pq or {}).get("price") or 0)
    cur = con.execute(
        "INSERT INTO orders(cycle_id,ts,symbol,side,qty,price,notional,status,reason,experiment_id,plan_version_id,"
        "decision_id,trigger,quote_price,quote_ts,checks_json,order_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'market')",
        (cycle_id or "", config.now_iso(), symbol, side, result.qty, price, result.notional, result.status,
         reason or result.message, exp["id"], plan["id"], decision_id, trigger, price or None,
         (pq or {}).get("quote_ts"), json.dumps(result.to_dict())))
    order_id = cur.lastrowid
    order = {"id": order_id, "status": result.status, "message": result.message, "rules": result.to_dict(), "symbol": symbol}
    if result.status != "APPROVED":
        return order
    n = result.qty
    buying = side in ("BUY", "COVER")
    fill = float((pq.get("ask") if buying else pq.get("bid")) or price)
    notional = n * fill
    fee = round(notional * hl["taker_fee"], 4)
    ledger.charge(con, exp["id"], "fee", fee, f"Hyperliquid taker fee ({n:g} {symbol})")
    realized = None
    if side in ("BUY", "SHORT"):
        perps.open_position(con, exp["id"], symbol, n if side == "BUY" else -n, fill, order_id, lev)
    else:
        realized = perps.close_position(con, exp["id"], symbol, n, fill, order_id)
    cost_bps = round((abs(fill - price) / price + hl["taker_fee"]) * 10_000, 2)
    con.execute("UPDATE orders SET status='FILLED', qty=?, price=?, notional=?, realized_pnl=?, filled_at=?, cost_bps=? "
                "WHERE id=?", (n, fill, round(notional, 2), realized, config.now_iso(), cost_bps, order_id))
    ledger.upsert_marks(con, {symbol: pq})
    ledger.snapshot(con, exp["id"], ledger.portfolio(con, exp["id"]), f"fill:{order_id}")
    verb = {"BUY": "Opened long", "SHORT": "Opened short", "SELL": "Sold (closed long)", "COVER": "Bought back (closed short)"}[side]
    order.update(status="FILLED", qty=n, price=fill, notional=round(notional, 2), realized_pnl=realized,
                 message=f"FILLED: {verb} {n:g} {perps.coin(symbol)} perp @ ${fill:,.6g}"
                         + (f" at {lev:g}x" if side in ("BUY", "SHORT") else "") + f"; fee ${fee:.2f}"
                         + (f"; realized ${realized:,.2f}" if realized is not None else ""))
    return order


def run_perp_exits(con: sqlite3.Connection, exp: dict, plan: dict, pquotes: dict) -> list[dict]:
    """Deterministic perp exits, even when the bot is paused: liquidation at the isolated-margin liquidation price,
    the position's stop-loss (long: the stop the odds set, else the plan's %; short: the plan's % above), and a stop
    when half the margin is lost."""
    out = []
    pf = ledger.portfolio(con, exp["id"])
    held = {p["symbol"]: p for p in pf["positions"] if perps.is_perp(p["symbol"])}
    if not held:
        return out
    stored = {r["symbol"]: r["stop_price"] for r in con.execute(
        "SELECT symbol, stop_price FROM position_stops WHERE experiment_id=?", (exp["id"],))}
    pct, cut = plan["params"]["stop_loss_pct"], config.rules()["hyperliquid"]["stop_margin_loss_pct"]
    for sym, p in held.items():
        q = pquotes.get(sym)
        if not q or not q.get("price"):
            continue
        price, long_ = float(q["price"]), p["qty"] > 0
        liq = perps.liquidation_price(p["qty"], p["avg_cost"], p["leverage"], q.get("max_leverage") or 1)
        pnl = perps.unrealized(p["qty"], p["avg_cost"], price)
        side, trigger, reason = ("SELL" if long_ else "COVER"), "stop_loss", None
        if (long_ and price <= liq) or (not long_ and price >= liq):
            trigger, reason = "margin_call", (f"Liquidated: price ${price:,.6g} reached the liquidation price "
                                              f"${liq:,.6g} ({p['leverage']:g}x isolated margin)")
        elif plan.get("template") != "one_shot":
            stop = stored.get(sym) if long_ and sym in stored else p["avg_cost"] * (1 - pct if long_ else 1 + pct)
            if (long_ and price <= stop) or (not long_ and price >= stop):
                reason = f"Stop-loss: price ${price:,.6g} {'fell below' if long_ else 'rose above'} its stop ${stop:,.6g}"
            elif pnl <= -cut * p["margin"]:
                reason = f"Perp stop: loss ${-pnl:,.2f} reached half the ${p['margin']:,.2f} margin"
        if reason:
            order = place_perp(con, exp, plan, side, sym, q, trigger, reason=reason)
            out.append({"symbol": sym, "reason": reason, "order": order})
    return out
