"""One analysis cycle in 8 steps / 4 rounds: scan -> technicals + odds -> evidence -> facts -> charts -> strategy
-> critic -> rules engine + paper broker. The cycle is summarized into the day's memory (memory.py) at the end."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import datetime

from pydantic import BaseModel, ValidationError

from . import (assets, benchmarks, buzz, config, db, deep, engine, evidence, goals, ledger, llm, market_calendar, marketdata,
               charts, context, discipline, futures, horizons, memory, notify, one_shot, options, perps, rules, setups, ta, timing, tools, universe)

_cycle_lock = threading.Lock()
_state_lock = threading.Lock()
STATE: dict = {"phase": "idle", "detail": "", "cycle_id": None, "since": None, "last_cycle_at": None,
               "cycle_started_at": None, "last_cycle_started_at": None}
RISK_ADDING = ("BUY", "SHORT", "BUY_CALL", "BUY_PUT")
TIMING: dict = {}  # conditions of the running cycle, recorded with its duration (timing.py)


def set_state(phase: str, detail: str = "", cycle_id: str | None = None) -> None:
    with _state_lock:
        STATE.update(phase=phase, detail=detail, since=config.now_iso())
        if cycle_id is not None or phase == "idle":
            STATE["cycle_id"] = cycle_id


def state() -> dict:
    with _state_lock:
        return dict(STATE)


def busy() -> bool:
    return _cycle_lock.locked()


def eta() -> dict | None:
    """Time left in the running cycle, from how long past cycles took under the same conditions."""
    st = state()
    if not st.get("cycle_started_at"):
        return None
    est = timing.estimate("trading_cycle", {"market_open": TIMING.get("market_open")}, match=("market_open",))
    elapsed = (config.now_utc() - datetime.fromisoformat(st["cycle_started_at"])).total_seconds()
    return {"elapsed_s": round(elapsed, 1), "remaining_s": timing.remaining(est["expected_s"], elapsed), "estimate": est}


def _safe(fn, *args):
    """Run an optional analysis tool; a failure means 'unavailable', never a crash of the whole cycle."""
    try:
        return fn(*args)
    except Exception:
        return None


def _run_stage(exp_id: int, cycle_id: str, stage: str, system: str, data: dict, schema: dict,
               model_cls: type[BaseModel] | None, images: list[str] | None = None) -> BaseModel | dict:
    started = time.time()
    output, error = None, None
    llm.last.tokens_in = llm.last.tokens_out = llm.last.num_ctx = llm.last.trimmed = None
    try:
        output = llm.call(stage, system, data, schema, images)
        return model_cls.model_validate(output) if model_cls else output
    except ValidationError as exc:
        error = "Schema validation failed: " + str(exc)[:800]
        raise
    except Exception as exc:
        error = str(exc)[:800]
        raise
    finally:
        use = llm.usage()
        with db.session() as con:
            con.execute(
                "INSERT INTO model_runs(cycle_id,ts,stage,model,input_json,output_json,duration_s,status,error,experiment_id,"
                "tokens_in,tokens_out,num_ctx) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cycle_id, config.now_iso(), stage, config.cfg()["models"][llm.STAGE_MODEL.get(stage, stage)],
                 json.dumps(data, default=str),
                 json.dumps(output) if output is not None else None, round(time.time() - started, 2),
                 "ERROR" if error else "OK", error, exp_id, use["tokens_in"], use["tokens_out"], use["num_ctx"]),
            )
            if use["trimmed"]:
                db.event(con, "INFO", "CONTEXT", f"{stage}: input trimmed to fit the model's window",
                         {"cycle_id": cycle_id, "notes": use["trimmed"][:8]}, exp_id)


def _features(ctx_builder, symbols: list[str], quotes: dict, positions: dict) -> dict:
    out = {}
    now = config.now_utc()
    for s in symbols:
        q = quotes.get(s)
        if not q:
            out[s] = {"unavailable": "no quote"}
            continue
        m = q.get("metrics") or {}
        age = (now - datetime.fromisoformat(q["quote_ts"])).total_seconds() / 60 if q.get("quote_ts") else None
        held = positions.get(s)
        out[s] = {
            "name": q.get("name"), "type": q.get("instrument_type"), "price": q.get("price"),
            "quote_age_minutes": round(age, 1) if age is not None else None,
            "change_vs_prev_close_pct": round((q["price"] / q["prev_close"] - 1) * 100, 2)
            if q.get("price") and q.get("prev_close") else None,
            "trend_15m": m.get("trend"), "sma10": m.get("sma10"), "sma20": m.get("sma20"),
            "return_last_bar_pct": round(m["return_1bar"] * 100, 2) if m.get("return_1bar") is not None else None,
            "return_20_bars_pct": round(m["return_20bar"] * 100, 2) if m.get("return_20bar") is not None else None,
            "volatility_per_bar_pct": round(m["volatility_20bar"] * 100, 3) if m.get("volatility_20bar") else None,
            "held": {"shares": round(held["qty"], 6), "avg_cost": round(held["avg_cost"], 2),
                     "pnl_pct": round(held["pnl_pct"] * 100, 2)} if held else None,
            "max_buy_dollars_allowed": ctx_builder(q),
        }
    return out


def scan(quotes: dict, watchlist: list[str], held: list[str], top: int = 8) -> list[str]:
    """Deterministic shortlist: every holding plus the watchlist names with the strongest, cleanest trends."""
    def score(s: str) -> float:
        m = (quotes.get(s) or {}).get("metrics") or {}
        if not m:
            return -99.0
        vol = max(m.get("volatility_20bar") or 0.0, 1e-4)
        return (1 if m.get("trend") == "up" else -1) * 0.5 + (m.get("return_20bar") or 0.0) / (vol * 5)
    ranked = sorted((s for s in watchlist if s not in held and s in quotes), key=score, reverse=True)
    return sorted(held) + ranked[:max(0, top - len(held))]


def _execute_step(con, cycle_id: str, exp_id: int, plan: dict, st: dict, quotes: dict, positions: dict,
                  paused: bool, hl: bool = False) -> dict | None:
    """Turn one approved plan step into a paper order (or a recorded skip). Updates `st` with the outcome."""
    action, sym = st["action"], st["symbol"]
    final = action if st.get("verdict") == "AGREE" and not st.get("skip_reason") else "HOLD"
    order, result = None, None
    if st.get("skip_reason"):
        result = st["skip_reason"]
    elif final == "HOLD":
        result = "Critic vetoed: " + st.get("critic_reason", "")
    elif paused:
        result = "Not placed: automation was paused during the cycle"
    elif action in ("SELL", "TRIM") and (sym not in positions or positions[sym]["qty"] < 0):
        result = f"Skipped: {sym} isn't owned (selling what you don't own is shorting)"
    elif action == "COVER" and not (sym in positions and positions[sym]["qty"] < 0):
        result = f"Skipped: there's no short position in {sym}"
    elif con.execute("SELECT 1 FROM orders WHERE experiment_id=? AND symbol=? AND status IN ('QUEUED','OPEN')",
                     (exp_id, sym)).fetchone():
        result = f"Skipped: an order for {sym} is already waiting to fill"
    cur = con.execute(
        "INSERT INTO decisions(cycle_id,ts,symbol,action,confidence,rationale,approved,risk_result,experiment_id,"
        "plan_version_id,proposed_action,plain_english,proposal_json,verdict_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cycle_id, config.now_iso(), sym, final if result is None else "HOLD", st["confidence"], st["reason"],
         int(st.get("verdict") == "AGREE"), result or "pending", exp_id, plan["id"], action, st["reason"],
         json.dumps(st), json.dumps({"verdict": st.get("verdict"), "reasons": [st.get("critic_reason", "")],
                                     "plain_english": st.get("critic_reason", "")})))
    decision_id = cur.lastrowid
    if result is None and hl:   # a Hyperliquid portfolio: the coin's step becomes a simulated perp order
        exp = engine.active_experiment(con)
        side = {"TRIM": "SELL"}.get(action, action) if action in ("BUY", "SHORT", "SELL", "COVER", "TRIM") else None
        if side is None:
            result = f"Skipped: {action} isn't possible on a Hyperliquid perp"
        else:
            psym = perps.symbol_for(sym)
            order = engine.place_perp(con, exp, plan, side, psym, quotes.get(psym), "model", st["confidence"],
                                      cycle_id, decision_id, st["reason"], fraction=0.5 if action == "TRIM" else 1.0,
                                      size_pct=st.get("size_pct") if side in ("BUY", "SHORT") else None)
            result = order["message"]
            con.execute("UPDATE decisions SET risk_result=?, rules_json=?, order_id=? WHERE id=?",
                        (result, json.dumps(order["rules"]), order["id"], decision_id))
    elif result is None and futures.is_future(sym):
        exp = engine.active_experiment(con)
        side = {"TRIM": "SELL"}.get(action, action) if action in ("BUY", "SHORT", "SELL", "COVER", "TRIM") else None
        if side is None:
            result = f"Skipped: {action} isn't a futures action"
        else:
            order = engine.place_future(con, exp, plan, side, sym, quotes.get(sym), "model", st["confidence"],
                                        cycle_id, decision_id, st["reason"])
            result = order["message"]
            con.execute("UPDATE decisions SET risk_result=?, rules_json=?, order_id=? WHERE id=?",
                        (result, json.dumps(order["rules"]), order["id"], decision_id))
    elif result is None:
        exp = engine.active_experiment(con)
        if options.is_option(sym) or action in ("BUY_CALL", "BUY_PUT"):
            if action in ("BUY_CALL", "BUY_PUT"):
                order = engine.place_option(con, exp, plan, "BUY", f"{sym} {'C' if action == 'BUY_CALL' else 'P'}",
                                            quotes.get(sym), "model", st["confidence"], cycle_id, decision_id, st["reason"])
            else:
                und = options.data_symbol(options.parse(sym)["underlying"])
                order = engine.place_option(con, exp, plan, "SELL", sym, quotes.get(und), "model", st["confidence"],
                                            cycle_id, decision_id, st["reason"])
        else:
            side = {"BUY": "BUY", "SHORT": "SHORT", "COVER": "COVER"}.get(action, "SELL")
            size = st.get("size_pct") if side == "BUY" else None
            order = engine.place(con, exp, plan, rules.Intent(side, sym, "model", st["confidence"],
                                                              0.5 if action == "TRIM" else 1.0, size_pct=size),
                                 quotes.get(sym), cycle_id, decision_id, st["reason"])
        result = order["message"]
        con.execute("UPDATE decisions SET risk_result=?, rules_json=?, order_id=?, symbol=? WHERE id=?",
                    (result, json.dumps(order["rules"]), order["id"], order.get("symbol", sym), decision_id))
    st.update(status=order["status"] if order else ("VETOED" if final == "HOLD" and not st.get("skip_reason") else "SKIPPED"),
              message=result, decision_id=decision_id, order_id=order["id"] if order else None)
    return order


def run_cycle(trigger: str = "scheduled") -> dict:
    if not _cycle_lock.acquire(blocking=False):
        return {"status": "busy"}
    cycle_id = uuid.uuid4().hex
    exp_id = None
    enabled_at_start = bool(config.cfg().get("enabled"))

    def paused() -> bool:
        """Pausing stops this cycle's orders: always for scheduled cycles, and for manual ones when automation was on
        at the start (Oct 12: a new portfolio's first analysis was paused mid-cycle and still bought three coins).
        A manual "Analyze now" pressed while already paused still trades, as before."""
        return not config.cfg().get("enabled") and (trigger == "scheduled" or enabled_at_start)
    started = time.time()
    TIMING.clear()
    TIMING.update(market_open=market_calendar.is_open())
    with _state_lock:
        STATE["cycle_started_at"] = STATE["last_cycle_started_at"] = config.now_iso()
    try:
        with db.session() as con:
            exp = engine.active_experiment(con)
            if not exp:
                return {"status": "no_experiment", "message": "Create an experiment first."}
            plan = engine.active_plan(con, exp)
            exp_id = exp["id"]
            held = list(ledger.positions(con, exp_id))
            con.execute("INSERT INTO cycles(id,started_at,status,experiment_id,trigger) VALUES(?,?,?,?,?)",
                        (cycle_id, config.now_iso(), "RUNNING", exp_id, trigger))
            db.event(con, "INFO", "CYCLE", f"Analysis cycle started ({trigger})", {"cycle_id": cycle_id}, exp_id)
        if plan.get("template") == "one_shot":
            out = one_shot.run(cycle_id, exp, plan, set_state, _run_stage, paused)
            TIMING["ok"] = True
            return out
        c = config.cfg()
        held_options = [s for s in held if options.is_option(s)]
        held_plain = [s for s in held if not options.is_option(s) and not futures.is_future(s) and not s.startswith("PM:")
                      and not perps.is_perp(s)]
        underlyings = {options.data_symbol(options.parse(s)["underlying"]) for s in held_options}
        market_open = market_calendar.is_open()
        focus = exp.get("focus") or "crypto"
        # A Hyperliquid portfolio runs the same coin analysis, but every trade is a simulated Hyperliquid perp
        # (orders and the ledger use "HL:BTC"; the analysis, the models and discipline see "BTC-USD").
        hl = focus == "hyperliquid"
        dsym = perps.symbol_for if hl else (lambda x: x)
        if hl:
            held_plain = sorted(set(held_plain) | {perps.coin_symbol(s) for s in held if perps.is_perp(s)})

        # STEP 1 (code): market-wide scan, prices, benchmarks -----------------------------------------------
        set_state("quotes", "Step 1 of 8: scanning every stock and Robinhood coin for movers", cycle_id)
        options_allowed = float(plan["params"].get("options_max_premium_pct", 0) or 0) > 0
        with db.session() as con:
            pf0 = ledger.portfolio(con, exp_id)
            held_values = {p["symbol"]: p["value"] for p in pf0["positions"]}
            settled0 = ledger.cash_state(con, exp_id)["settled"]
        buzz_picks = (_safe(buzz.picks) or {}) if focus != "stocks" else {}
        if hl:   # coins only: every seat goes to crypto, and only coins Hyperliquid lists as perps can be traded
            shortlist, scan_info = universe.shortlist("crypto_only", False, False, held_plain, c["watchlist"],
                                                      held_values=held_values, limit=20, extra=buzz_picks)
            hl_markets = _safe(perps.markets) or {}
            shortlist = [s for s in shortlist if s in held_plain or perps.listed(s, hl_markets)]
        else:
            shortlist, scan_info = universe.shortlist(focus, market_open, options_allowed and market_open, held_plain,
                                                      c["watchlist"], held_values=held_values, limit=20, extra=buzz_picks)
        fut_cap = 0.0 if hl else float(plan["params"].get("futures_max_margin_pct", 0) or 0)
        # Futures margin comes out of settled cash: offer only contracts the account can actually post margin for.
        fut_budget = min(fut_cap * pf0["equity"], settled0)
        held_futures = [s for s in held if futures.is_future(s)]
        fut_cands = ([c for c in ("/" + x for x in config.rules()["futures"]["bot_candidates"].get(focus, []))
                      if futures.spec(c)["initial_margin"] <= fut_budget]
                     if fut_cap > 0 and futures.session_open() else [])
        fut_all = sorted(set(fut_cands) | set(held_futures))
        quote_syms = sorted(set(shortlist) | underlyings | (set(c["watchlist"]) if market_open else set())
                            | {futures.data_symbol(s) for s in fut_all})
        quotes, qerrors = marketdata.fetch_quotes(quote_syms + ["SPY"])
        quotes.update(futures.quotes_for(fut_all, quotes))
        if hl:   # the coin's own history drives the analysis; the price, bid/ask and freshness come from Hyperliquid
            pq = _safe(perps.quotes_for, shortlist, True) or {}
            quotes.update(pq)
            for s in shortlist:
                hq = pq.get(perps.symbol_for(s))
                if hq and s in quotes:
                    quotes[s] = {**quotes[s], "price": hq["price"], "quote_ts": hq["quote_ts"]}
        missing_held = [s for s in held_plain if s not in quotes]
        if missing_held:  # retry once: a holding must never silently drop out of the analysis
            retry, _ = marketdata.fetch_quotes(missing_held)
            quotes.update(retry)
            still = [s for s in missing_held if s not in quotes]
            if still:
                with db.session() as con:
                    db.event(con, "WARN", "DATA", "No price for a holding this cycle; the bot can't judge it until "
                             "prices return (its stop-loss still uses the last price)", {"symbols": still}, exp_id)
        shortlist = [s for s in shortlist if s in quotes and not futures.is_future(s)]
        with db.session() as con:
            ledger.upsert_marks(con, quotes)
            if held_options:
                options.mark_positions(con, held_options, quotes)
            if trigger == "scheduled" and market_open:
                actions = benchmarks.run_sma_rule(con, exp_id, exp["account_mode"], plan["params"], quotes, c["watchlist"])
                if actions:
                    db.event(con, "INFO", "BENCHMARK", "Simple rule traded: " + ", ".join(actions), {}, exp_id)
            benchmarks.mark(con, exp_id, quotes)

        # STEP 2 (code): technicals + measured odds on ~20 candidates, keep the best ~10 --------------------
        set_state("analysis", f"Step 2 of 8: technical analysis and trade odds on {len(shortlist)} candidates", cycle_id)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as pool:
            daily = dict(zip(shortlist, pool.map(lambda x: _safe(setups.daily_bars, x) or [], shortlist)))
        tech, setup = {}, {}
        for s in shortlist:
            q = quotes[s]
            tech[s] = _safe(ta.analyze, q.get("bars") or [], daily[s]) if tools.enabled("technicals") else None
            setup[s] = (_safe(setups.setup, s, q, daily[s], plan["params"], market_open, options_allowed and market_open)
                        if tools.enabled("odds") else None)
        keep = [s for s in shortlist if s in held_plain or s in c["watchlist"] or s in buzz_picks]
        ranked = sorted((s for s in shortlist if s not in keep),
                        key=lambda x: ((setup[x] or {}).get("best", {}).get("move_ev_pct", -99),
                                       (tech[x] or {}).get("signals", {}).get("composite", 0)), reverse=True)
        analyzed = list(shortlist)
        shortlist = keep + ranked[:max(0, 10 - len(keep))]
        scan_info["deep_analyzed"] = analyzed

        # STEP 3 (code): evidence and market context ---------------------------------------------------------
        set_state("evidence", "Step 3 of 8: news, filings, sentiment, funding and prediction-market odds", cycle_id)
        mctx = (_safe(context.market_context, [x.removesuffix("-USD") for x in shortlist if x.endswith("-USD")]) or {}
                if tools.enabled("market_context") else {})
        cached = evidence.latest(20, shortlist)
        ev = cached["payload"] if cached else evidence.collect_and_store("analysis-cycle", shortlist)
        ev_compact = evidence.compact(ev, shortlist)

        with db.session() as con:
            pf = ledger.portfolio(con, exp_id)
            positions = ledger_positions = {p["symbol"]: p for p in pf["positions"]}
            if hl:   # each perp appears under its coin, with its notional as the value
                positions = {perps.coin_symbol(s): {**p, "symbol": perps.coin_symbol(s),
                                                    "value": p["notional"] * (1 if p["qty"] > 0 else -1)}
                             for s, p in ledger_positions.items() if perps.is_perp(s)}
            snaps = ledger.equity_series(con, exp_id)
            base_ctx = engine.build_context(con, exp, plan, None)
            # discipline is stored under the traded symbol; perps are mapped back to their coin
            discipline_locks = {perps.coin_symbol(k): v for k, v in discipline.hold_locks(
                con, exp_id, [dsym(s) for s in positions],
                prices={dsym(s): (quotes.get(s) or {}).get("price") for s in positions}).items()}
            planned_holds = {perps.coin_symbol(k): v for k, v in discipline.holds(con, exp_id).items()}
            discipline_trims = discipline.trims_today(con, exp_id)
            discipline_rebuys = {perps.coin_symbol(k): v for k, v in
                                 discipline.rebuy_blocks(con, exp_id, [dsym(s) for s in shortlist]).items()}
            position_stops = {perps.coin_symbol(k): v for k, v in discipline.stop_levels(
                con, exp_id, ledger_positions, plan["params"]["stop_loss_pct"]).items()}
            con.execute("UPDATE cycles SET market_snapshot=?, evidence_snapshot=? WHERE id=?",
                        (json.dumps({s: marketdata.public(q) for s, q in quotes.items()}),
                         json.dumps({"compact": ev_compact, "collected_at": ev.get("collected_at"),
                                     "quote_errors": qerrors, "shortlist": shortlist}), cycle_id))
            ledger.snapshot(con, exp_id, pf, "cycle")

        hl_lev = config.rules()["hyperliquid"]["bot_leverage"]

        def cap(q):
            if hl:   # cash not already posted as margin, at the bot's leverage
                return round(max(0.0, base_ctx.cash - perps.margin_in_use(base_ctx.positions)) * hl_lev, 2)
            base_ctx.quote = q
            return rules.buy_capacity(base_ctx, q["symbol"])

        options_budget = float(plan["params"].get("options_max_premium_pct", 0) or 0) * pf["equity"]
        features = _features(cap, shortlist, quotes, positions)
        reads = _safe(buzz.reads_for, shortlist) or {}
        deep_reads = _safe(deep.reads_for, shortlist) or {}
        ladders: dict[str, dict | None] = {}
        for s in shortlist:
            q = quotes.get(s) or {}
            features[s]["why_picked"] = scan_info["why"].get(s, "")
            features[s]["technicals"] = ta.brief(tech.get(s))
            features[s]["setup"] = setups.brief(setup.get(s))
            # the same odds for 5/10/20/30-day holds: a BUY picks one (hold_days) and is held that long
            ladders[s] = _safe(horizons.ladder, daily.get(s) or [], q.get("price"), horizons.cost_for(s)) \
                if tools.enabled("odds") else None
            features[s]["hold_options"] = horizons.brief(ladders[s])
            if s in reads:   # the model's reading of the coin's chatter, weighed against its technicals
                features[s]["buzz_read"] = reads[s]
            if s in deep_reads:   # yesterday's full-day read: every trade, the order book, futures and all the chatter
                features[s]["deep_read"] = deep_reads[s]
            if s in planned_holds:
                h = planned_holds[s]
                features[s]["planned_hold"] = {"hold_days": h["hold_days"], "until": h["hold_until"][:16],
                                               "target": h["target"], "why": h["basis"]}
            if q.get("instrument_type") == "CRYPTOCURRENCY":
                features[s].update({k: q.get(k) for k in ("change_1h_pct", "change_24h_pct", "change_7d_pct",
                                                          "volume_24h", "market_cap")})
            if hl and perps.symbol_for(s) in quotes:
                features[s]["hyperliquid"] = perps.brief(quotes[perps.symbol_for(s)], ledger_positions.get(perps.symbol_for(s)))
        if options_budget > 0 and market_open:
            for s in shortlist:
                q = quotes.get(s) or {}
                if q.get("instrument_type") in ("EQUITY", "ETF") and q.get("price"):
                    try:
                        call = options.quote(options.choose_contract(s, "C", q["price"]), q["price"])
                        put = options.quote(options.choose_contract(s, "P", q["price"]), q["price"])
                        features[s]["options_30d_atm"] = {"call_cost_per_contract": call["contract_cost"],
                                                          "put_cost_per_contract": put["contract_cost"],
                                                          "expiry": call["expiry"], "strike": call["strike"]}
                    except Exception:
                        pass
        for s in fut_all:
            q, sp = quotes.get(s), futures.spec(s)
            if not q:
                continue
            fp = positions.get(s)
            features[s] = {"name": sp["name"], "type": "FUTURE", "price": q["price"],
                           "change_vs_prev_close_pct": round((q["price"] / q["prev_close"] - 1) * 100, 2) if q.get("prev_close") else None,
                           "trend_15m": (q.get("metrics") or {}).get("trend"),
                           "dollars_per_point": sp["multiplier"], "notional_per_contract": round(q["price"] * sp["multiplier"]),
                           "margin_per_contract": sp["initial_margin"],
                           "held": {"contracts": fp["qty"], "avg_price": round(fp["avg_cost"], 2), "open_pnl": round(fp["value"], 2)}
                           if fp else None,
                           "how_to_trade": "BUY = go long, SHORT = go short, SELL closes a long, COVER closes a short"}
        option_positions = []
        for s in held_options:
            und = options.parse(s)["underlying"]
            p, sp = positions.get(s), options.spot(und, quotes.get(options.data_symbol(und)))
            if not p or not sp:
                continue
            oq = options.quote(s, sp)
            option_positions.append({"symbol": s, "what": options.describe(s), "contracts": p["qty"],
                                     "cost": round(p["cost_basis"], 2), "value": round(p["value"], 2),
                                     "pnl_pct": round(p["pnl_pct"] * 100, 1), "days_to_expiry": oq["days_to_expiry"],
                                     "delta": oq["delta"]})
        goal = goals.metrics(exp["starting_equity"], pf["equity"], exp["target_value"], exp["target_date"],
                             exp["created_at"], snaps)
        account = {
            "cash": pf["cash"], "equity": round(pf["equity"], 2),
            "buying_power": {"crypto": round(rules.buying_power(base_ctx, "CRYPTOCURRENCY"), 2),
                             "stocks_etfs": round(rules.buying_power(base_ctx, "EQUITY"), 2)},
            "account_type": exp["account_mode"], "holdings": sorted(held_plain), "option_positions": option_positions,
            "trades_used_today": base_ctx.trades_today, "trades_allowed_today": plan["params"]["max_trades_per_day"],
            "trades_left_today": max(0, plan["params"]["max_trades_per_day"] - base_ctx.trades_today),
            "hold_locked_hours": discipline_locks, "trimmed_today": sorted(discipline_trims),
            "no_rebuy_hours": discipline_rebuys,
            "stop_losses": {s: round(v["stop"], 6) for s, v in position_stops.items()},
            "options_budget": round(options_budget, 2) if market_open else 0,
            "stock_market_open": market_open, "focus": focus,
            "short_selling_allowed": bool(plan["params"].get("allow_short") and exp["account_mode"] == "margin"
                                          and pf["equity"] >= config.rules()["margin"]["min_equity_to_borrow"]
                                          and market_open),
            "short_positions": sorted(s for s, p in positions.items() if p["qty"] < 0),
            "futures_allowed": bool(fut_cands), "futures_margin_budget": round(fut_budget, 2),
            "allocation": {k: f"{v['pct']:.0%}" for k, v in assets.allocation(
                pf["cash"], pf["positions"], {s: (quotes.get(s) or {}).get("instrument_type") for s in positions}).items()},
        }
        if hl:
            account.update(
                buying_power={"crypto": cap({}), "stocks_etfs": 0.0}, stock_market_open=False, short_selling_allowed=False,
                venue="Hyperliquid perpetual futures (simulated: real prices and funding, paper money)",
                venue_rules=(f"Every BUY opens or adds to a {hl_lev:g}x long perp on that coin; SELL closes it and TRIM "
                             "closes half. Fills are at the real Hyperliquid bid/ask plus a 0.045% fee each way. "
                             "Holding a perp pays or earns funding every hour (features.<symbol>.hyperliquid."
                             "funding_apr_pct: positive means longs pay that yearly rate), so a long held for weeks "
                             "costs that funding on top of fees; weigh it like a holding cost."))
        plan_brief = {"name": plan["label"], "risk_level": plan.get("risk_level"), "risk_reason": plan.get("risk_reason"),
                      "min_confidence": plan["params"]["min_confidence"],
                      "max_position_pct": plan["params"]["max_position_pct"], "stop_loss_pct": plan["params"]["stop_loss_pct"],
                      "max_positions": plan["params"]["max_positions"], "open_positions": len(positions),
                      "new_positions_allowed_now": max(0, plan["params"]["max_positions"] - len(positions)),
                      "leveraged_etfs_allowed": plan["params"].get("allow_leveraged", False),
                      "options_allowed": options_budget > 0}
        goal_brief = {"summary": goals.describe(goal), "target_value": goal.get("target_value"),
                      "target_date": goal.get("target_date"), "remaining_trading_days": goal.get("remaining_trading_days"),
                      "required_daily_return": goal.get("required_daily_return"), "progress": goal.get("progress"),
                      "actual_daily_pace": goal.get("actual_daily_pace")}
        now_et = config.now_utc().astimezone(config.ET).strftime("%a %Y-%m-%d %H:%M ET")

        # STEP 4 (qwen3.5): facts ---------------------------------------------------------------------------
        set_state("model", "Step 4 of 8: reading the news and filings (qwen3.5:9b)", cycle_id)
        facts = _run_stage(exp_id, cycle_id, "extractor", llm.EXTRACTOR_PROMPT,
                           {"time": now_et, "evidence": ev_compact, "held": sorted(held_plain),
                            "moves": {k: {x: v.get(x) for x in ("change_vs_prev_close_pct", "change_24h_pct", "trend_15m")
                                          if v.get(x) is not None} for k, v in features.items() if k in shortlist}},
                           llm.facts_schema(shortlist), llm.Facts)

        # STEP 5 (qwen3.5 vision): read chart images of the top candidates --------------------------------
        top = sorted((x for x in shortlist if tech.get(x) and tools.enabled("chart_vision")),  # enough history to chart
                     key=lambda x: -abs((setup.get(x) or {}).get("best", {}).get("move_ev_pct", 0)))[:3]
        chart_urls = {}
        images = []
        chart_dir = config.data_dir() / "charts" / cycle_id
        chart_dir.mkdir(parents=True, exist_ok=True)
        for s in top:
            png = _safe(charts.render, s, quotes[s].get("bars") or [], daily.get(s) or [], tech.get(s))
            if png:
                name = s.replace("/", "_") + ".png"
                (chart_dir / name).write_bytes(png)
                chart_urls[s] = f"/api/charts/{cycle_id}/{name}"
                images.append((s, charts.b64(png)))
        TIMING["charts"] = len(images)
        if images:
            set_state("model", f"Step 5 of 8: looking at the charts of {', '.join(x for x, _ in images)} (qwen3.5 vision)", cycle_id)
            try:
                reads = _run_stage(exp_id, cycle_id, "chart_reader", llm.CHART_PROMPT,
                                   {"symbols": [x for x, _ in images]}, llm.chart_schema([x for x, _ in images]),
                                   llm.ChartReads, images=[b for _, b in images])
                for r in reads.charts:
                    if r.symbol in features:
                        features[r.symbol]["chart_read"] = r.model_dump(exclude={"symbol"})
            except Exception:
                pass  # chart reading is optional; the plan continues on numbers and news

        # STEP 6 (gpt-oss, medium thinking): goal -> strategy -> steps --------------------------------------
        set_state("model", "Step 6 of 8: planning a strategy toward your goal (gpt-oss:20b)", cycle_id)
        step_symbols = shortlist + held_options + [s for s in fut_all if s in features]
        recalled = _safe(memory.recall, shortlist) or {}
        # What code will refuse to buy right now, so the plan is built around real options.
        facts_list = [f.model_dump() for f in facts.symbols]
        not_buyable = {}
        for s in shortlist:
            long_side = ((features.get(s) or {}).get("setup") or {}).get("long") or {}
            if long_side.get("low_confidence"):
                not_buyable[s] = "too few past examples to trust the odds"
            elif ladders.get(s) and not horizons.best_hold(ladders[s]):
                not_buyable[s] = ("no allowed holding period (10+ days, or an exceptional 5) has enough past examples "
                                  "and beats cash")
            elif s in discipline_rebuys:
                not_buyable[s] = f"sold recently: no buying back for {discipline_rebuys[s]:g} more hours"
            elif discipline.red_flags(s, ev_compact, facts_list, (features.get(s) or {}).get("name")):
                not_buyable[s] = "credible bad news"
        account["not_buyable_now"] = not_buyable
        # a symbol code won't buy and that isn't held has nothing to plan: leave it out of the choices entirely
        # (Sep 30: the strategist kept planning DOT although it was listed as not buyable)
        step_symbols = [x for x in step_symbols if x not in not_buyable or x in positions] or step_symbols
        strategy = _run_stage(exp_id, cycle_id, "strategist", llm.STRATEGIST_PROMPT,
                              {"time": now_et, "market_open": market_open, "goal": goal_brief, "account": account,
                               "plan": plan_brief, "market_context": mctx, "facts": facts.model_dump(),
                               "features": features, "memory_today": recalled},
                              llm.plan_schema(step_symbols, shorts=account["short_selling_allowed"] or
                                              bool(account["short_positions"]) or bool(fut_all)), llm.PortfolioPlan)
        steps = [st.model_dump() for st in strategy.steps[:4]]
        TIMING["critic"] = any(st["action"] != "HOLD" for st in steps)

        # Kelly sizing from the measured odds (half-Kelly, floor 2%, capped by the plan's max position)
        choices = config.rules()["bot_discipline"]["hold_days_choices"]
        for st in steps:
            if st["action"] == "BUY":
                d = ((setup.get(st["symbol"]) or {}).get("directions") or {}).get("long") or {}
                lad = ladders.get(st["symbol"]) or {}
                pick = lad.get(str(st.get("hold_days"))) if st.get("hold_days") in choices else None
                if pick and not pick.get("allowed"):   # shorter than the 10-day minimum without exceptional odds
                    pick = None
                min_days = config.rules()["bot_discipline"]["min_hold_days"]
                pick = pick or horizons.best_hold(lad) or lad.get(str(min_days))
                if pick:   # size, check and protect the buy with the odds of the holding period it will be held for
                    st["hold_days"], st["hold_setup"] = pick["hold_days"], pick
                    d = pick
                else:
                    st["hold_days"] = min_days
                k = (d.get("kelly_pct") or 0) / 100
                st["size_pct"] = round(max(config.rules()["sizing"]["min_position_pct"],
                                           min(k, plan["params"]["max_position_pct"])), 4)

        # Discipline rules (discipline.py), then today's trade limit, both enforced by code before the critic.
        actionable = [i for i, st in enumerate(steps) if st["action"] != "HOLD"]
        # sales in this plan run first, and on an Instant account their money can be used right away
        freed = 0.0
        if exp["account_mode"] != "cash":
            for st in steps:
                p = positions.get(st["symbol"]) or {}
                if st["action"] in ("SELL", "TRIM") and p.get("qty", 0) > 0 and st["symbol"] not in discipline_locks:
                    freed += (p.get("value") or 0) * (0.5 if st["action"] == "TRIM" else 1.0)
        for i in actionable:
            st = steps[i]
            setup_for_check = (features.get(st["symbol"]) or {}).get("setup")
            if st.get("hold_setup"):
                setup_for_check = {**(setup_for_check or {}), "long": st["hold_setup"]}
            why = discipline.check(st, setup_brief=setup_for_check,
                                   evidence_compact=ev_compact, facts=facts_list, equity=pf["equity"],
                                   buying_power=account["buying_power"]["stocks_etfs" if not st["symbol"].endswith("-USD")
                                                                        else "crypto"] + freed,
                                   held_value=(positions.get(st["symbol"]) or {}).get("value"),
                                   locks=account["hold_locked_hours"], trims=discipline_trims,
                                   name=(features.get(st["symbol"]) or {}).get("name"), rebuys=discipline_rebuys)
            if why:
                st["skip_reason"] = why
        blocked_buys = {steps[i]["symbol"] for i in actionable
                        if steps[i]["action"] in RISK_ADDING and steps[i].get("skip_reason")}
        for i in actionable:
            st = steps[i]
            if st["action"] in ("SELL", "TRIM") and not st.get("skip_reason"):
                why = " ".join(str(st.get(k) or "") for k in ("reason", "bull_case", "instrument_choice")).upper()
                funded = [b for b in blocked_buys if re.search(rf"\b{re.escape(b.removesuffix('-USD'))}\b", why)]
                if funded:   # the sale was only to make room or cash for a buy that code refused
                    st["skip_reason"] = (f"Skipped: this sale was to make room for {funded[0]}, which was blocked, so "
                                         "there's no reason to pay the trading cost.")
        allowed = [i for i in actionable if not steps[i].get("skip_reason")]
        for i in allowed[account["trades_left_today"]:]:   # most important first; the rest wait for tomorrow
            steps[i]["skip_reason"] = (f"Skipped: today's limit of {account['trades_allowed_today']} bot trades is used "
                                       "up; it can be reconsidered tomorrow.")
        allowed = allowed[:account["trades_left_today"]]
        # STEP 7 (critic): the critic reviews steps that ADD risk; exits (SELL/TRIM/COVER) reduce risk and go
        # straight to the rules engine (the critic sees them as context).
        review = [i for i in allowed if steps[i]["action"] in RISK_ADDING]
        for i in allowed:
            if steps[i]["action"] not in RISK_ADDING:
                steps[i]["verdict"], steps[i]["critic_reason"] = "AGREE", "Exits reduce risk, so they don't need the critic."
        plan_verdict = None
        if review:
            set_state("model", "Step 7 of 8: critic reviewing each step (" + config.cfg()["models"]["critic"] + ")", cycle_id)
            involved = {steps[i]["symbol"] for i in actionable}
            plan_verdict = _run_stage(exp_id, cycle_id, "critic", llm.PLAN_CRITIC_PROMPT,
                                      {"steps": [{"step": i, **steps[i]} for i in review],
                                       "exits_in_the_same_plan": [{k: steps[i][k] for k in ("action", "symbol", "reason")}
                                                                  for i in allowed if i not in review],
                                       "facts": [f.model_dump() for f in facts.symbols if f.symbol in involved],
                                       "features": {s: {k: v for k, v in (features.get(s) or {}).items()
                                                        if k in ("price", "type", "why_picked", "technicals", "setup",
                                                                 "hold_options", "chart_read", "held", "change_24h_pct",
                                                                 "change_7d_pct", "buzz_read", "deep_read")}
                                                    for s in involved if s in features},
                                       "option_positions": option_positions, "account": account, "plan": plan_brief,
                                       "goal": goal_brief["summary"]},
                                      llm.PLAN_VERDICT_SCHEMA, llm.PlanVerdict)
        verdicts = {v.step: v for v in (plan_verdict.verdicts if plan_verdict else [])}
        for i in review:
            v = verdicts.get(i)
            steps[i]["verdict"] = v.verdict if v else "VETO"
            steps[i]["critic_reason"] = v.reason if v else "The critic did not review this step, so it is skipped."
        # STEP 8 (code): execute through the rules engine -----------------------------------------------------
        set_state("rules", "Step 8 of 8: executing the plan through the safety rules", cycle_id)
        order_rank = {"SELL": 0, "TRIM": 0, "COVER": 0, "SHORT": 1, "BUY": 1, "BUY_CALL": 2, "BUY_PUT": 2}
        is_paused = paused()
        orders_out = []
        with db.session() as con:
            for i in sorted(actionable, key=lambda k: (order_rank[steps[k]["action"]], k)):
                order = _execute_step(con, cycle_id, exp_id, plan, steps[i], quotes, positions, is_paused, hl)
                orders_out.append(order)
                if order and order.get("status") == "FILLED" and steps[i]["action"] == "BUY":
                    # the position's stop-loss goes where its odds assumed, and it's held for the period it was bought for
                    sym, hs = steps[i]["symbol"], steps[i].get("hold_setup")
                    fill = order.get("price") or quotes[sym]["price"]
                    risk = (hs or (((features.get(sym) or {}).get("setup") or {}).get("long") or {})).get("risk_pct")
                    discipline.set_stop(con, exp_id, dsym(sym), fill, risk,
                                        f"where its {steps[i]['hold_days']}-day odds put the stop, under the price it was bought at")
                    target = round(fill * (1 + hs["reward_pct"] / 100), 8) if hs else None
                    discipline.set_hold(con, exp_id, dsym(sym), steps[i]["hold_days"], target,
                                        f"bought as a {steps[i]['hold_days']}-day hold"
                                        + (f" (target ${target:,.4g})" if target else ""))
            # holdings you started with (or added by hand) get the same kind of stop the first time they're analyzed
            for s, p in positions.items():
                basis = position_stops.get(s, {}).get("basis", "")
                if p["qty"] > 0 and s in features and not any(x in basis for x in ("two normal", "price when first analyzed",
                                                                                  "-day odds")):
                    risk = ((features[s].get("setup") or {}).get("long") or {}).get("risk_pct")
                    discipline.set_stop(con, exp_id, dsym(s), features[s].get("price"), risk,
                                        "two normal daily moves under the price when first analyzed")
            for i, st in enumerate(steps):
                if st["action"] == "HOLD":
                    st.update(status="HOLD", message="Hold: no action")
            if not actionable:
                con.execute(
                    "INSERT INTO decisions(cycle_id,ts,symbol,action,confidence,rationale,approved,risk_result,experiment_id,"
                    "plan_version_id,proposed_action,plain_english,proposal_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cycle_id, config.now_iso(), steps[0]["symbol"] if steps else "PORTFOLIO", "HOLD",
                     max([st["confidence"] for st in steps] or [0]), strategy.strategy, 1, "No order requested",
                     exp_id, plan["id"], "HOLD", strategy.plain_english, strategy.model_dump_json()))
            plan_record = {"goal_assessment": strategy.goal_assessment, "strategy": strategy.strategy,
                           "plain_english": strategy.plain_english, "risk_flags": strategy.risk_flags, "steps": steps,
                           "critic": plan_verdict.plain_english if plan_verdict else None, "shortlist": shortlist,
                           "scan": {"universe": scan_info["universe"], "why": {k: v for k, v in scan_info["why"].items()
                                                                               if k in shortlist},
                                    "deep_analyzed": scan_info.get("deep_analyzed", []),
                                    "errors": scan_info["errors"], "market_open": market_open, "focus": focus},
                           "charts": chart_urls, "market_context": mctx,
                           "rounds": [
                               {"round": 1, "name": "Scan everything (code)", "count":
                                   (scan_info["universe"].get("stocks") or 0) + (scan_info["universe"].get("crypto") or 0),
                                "detail": f"{scan_info['universe'].get('crypto', 0)} Robinhood coins + "
                                          f"{scan_info['universe'].get('stocks', 0)} US stocks scored for movement and liquidity"},
                               {"round": 2, "name": "Technicals + measured odds (code)",
                                "count": len(scan_info.get("deep_analyzed", [])),
                                "detail": "RSI, MACD, ADX, channels, patterns and 1-year odds for each candidate"},
                               {"round": 3, "name": "News, sentiment, charts (AI)", "count": len(shortlist),
                                "detail": "credibility-weighted news, prediction markets, funding and chart images"},
                               {"round": 4, "name": "Final decision (AI + critic)",
                                "count": sum(1 for st in steps if st["action"] != "HOLD"),
                                "detail": "trades chosen vs. holding cash, sized with half-Kelly"}],
                           "assets": {x: {k: features[x].get(k) for k in ("name", "price", "type", "change_vs_prev_close_pct",
                                                                          "change_24h_pct", "change_7d_pct", "why_picked",
                                                                          "chart_read", "held")}
                                      for x in shortlist if x in features},
                           "setups": {x: setups.brief(setup.get(x)) for x in shortlist if setup.get(x)},
                           "hold_options": {x: ladders.get(x) for x in shortlist if ladders.get(x)},
                           "hold_options_short": {x: _safe(horizons.ladder, daily.get(x) or [],
                                                           (quotes.get(x) or {}).get("price"), horizons.cost_for(x), -1)
                                                  for x in shortlist if daily.get(x)},
                           "technicals": {x: ta.brief(tech.get(x)) for x in shortlist if tech.get(x)},
                           "goal": goal_brief, "created_at": config.now_iso()}
            first = next((steps[i]["action"] for i in actionable if steps[i].get("status") == "FILLED"), "HOLD")
            con.execute("UPDATE predictions SET actual=? WHERE cycle_id=?", (first if first in ("BUY", "SELL") else
                        ("SELL" if first == "TRIM" else "BUY" if first.startswith("BUY") else "HOLD"), cycle_id))
            con.execute("UPDATE cycles SET finished_at=?, status='OK', plan_json=? WHERE id=?",
                        (config.now_iso(), json.dumps(plan_record), cycle_id))
            try:
                memory.remember_cycle(con, cycle_id, plan_record, {x: features[x] for x in shortlist if x in features},
                                      facts.model_dump(), mctx, scan_info["universe"])
            except Exception as exc:  # memory is a helper; never lose the cycle over it
                db.event(con, "WARN", "MEMORY", "Could not save this cycle's notes", {"error": str(exc)[:300]}, exp_id)
            db.event(con, "INFO", "PLAN", f"Plan: {len(actionable)} action step(s), "
                     f"{sum(1 for st in steps if st.get('status') == 'FILLED')} filled", {"cycle_id": cycle_id}, exp_id)
        filled = [o for o in orders_out if o and o.get("status") in ("FILLED", "QUEUED")]
        if filled:
            notify.send(f"Paper trades: {len(filled)}", "\n".join(o["message"] for o in filled)[:900] +
                        f"\nPlan: {strategy.plain_english}", tags="chart_with_upwards_trend")
        TIMING["ok"] = True
        return {"status": "ok", "cycle_id": cycle_id, "plan": plan_record, "orders": orders_out}
    except Exception as exc:
        with db.session() as con:
            con.execute("UPDATE cycles SET finished_at=?, status='ERROR', error=? WHERE id=?",
                        (config.now_iso(), str(exc)[:1000], cycle_id))
            con.execute("UPDATE predictions SET actual='ERROR' WHERE cycle_id=?", (cycle_id,))
            db.event(con, "ERROR", "CYCLE", "Analysis cycle failed; no order placed (HOLD)",
                     {"cycle_id": cycle_id, "error": str(exc)[:500]}, exp_id)
        llm.unload_all()
        return {"status": "error", "cycle_id": cycle_id, "error": str(exc)}
    finally:
        if exp_id is not None:
            _safe(timing.record, "trading_cycle", time.time() - started, dict(TIMING), bool(TIMING.pop("ok", False)))
        with _state_lock:
            STATE["last_cycle_at"] = config.now_iso()
            STATE["cycle_started_at"] = None
        set_state("idle")
        _cycle_lock.release()
