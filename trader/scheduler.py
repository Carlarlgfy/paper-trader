"""Background jobs: analysis cycles, market ticks (marks, queued orders, stop-losses), evidence and reports."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

from . import (assets, benchmarks, buzz, config, crypto_report, deep, daily_wrap, db, engine, evidence, experiments, futures, ledger, options, perps,
               orders, daily, image_import, llm, predictions, market_calendar, marketdata, notify, pipeline,
               reports)

log = logging.getLogger("trader.scheduler")
SNAPSHOT_EVERY = timedelta(minutes=5)
_last_snapshot: dict[int, datetime] = {}
_paused_stop_warned: set[str] = set()


def recover_interrupted() -> None:
    with db.session() as con:
        n = con.execute("UPDATE cycles SET status='INTERRUPTED', finished_at=?, error='Service restarted mid-cycle' "
                        "WHERE status='RUNNING'", (config.now_iso(),)).rowcount
        if n:
            db.event(con, "WARN", "CYCLE", f"{n} cycle(s) interrupted by a restart; no orders were placed for them")
        # Remember when the last cycle ran, so a restart (e.g. a deploy) doesn't start an extra cycle right away.
        last, started = con.execute("SELECT MAX(COALESCE(finished_at, started_at)), MAX(started_at) FROM cycles "
                                    "WHERE status='OK'").fetchone()
    if last:
        with pipeline._state_lock:
            pipeline.STATE["last_cycle_at"], pipeline.STATE["last_cycle_started_at"] = last, started


def _symbols_to_mark(con, exp_id: int) -> list[str]:
    """Quote symbols to fetch: stock/ETF/crypto holdings, option underlyings, SPY, queued orders, benchmark holdings."""
    held = set(ledger.positions(con, exp_id))
    syms = {s for s in held if not options.is_option(s) and not futures.is_future(s) and not perps.is_perp(s)}
    syms |= {options.data_symbol(options.parse(s)["underlying"]) for s in held if options.is_option(s)}
    syms |= {futures.data_symbol(s) for s in held if futures.is_future(s)}
    syms = {s for s in syms if not predictions.is_prediction(s)}
    syms |= {"SPY"}
    syms |= {r["symbol"] for r in con.execute("SELECT symbol FROM orders WHERE experiment_id=? AND status IN ('QUEUED','OPEN')",
                                              (exp_id,))}
    syms |= {r["symbol"] for r in con.execute("SELECT symbol FROM recurring WHERE experiment_id=? AND active=1", (exp_id,))}
    sma = benchmarks.load(con, exp_id).get("sma_rule") or {}
    return sorted(syms | set(sma.get("positions", {})))


def market_tick() -> None:
    """Every minute: refresh marks; if automation is on, fill queued orders and run stop-losses.
    Stocks/ETFs only during the regular session; crypto around the clock."""
    now = config.now_utc()
    market_open = market_calendar.is_open(now)
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp:
            return
        symbols = _symbols_to_mark(con, exp["id"])
        for r in predictions.refresh(con, exp, engine.active_plan(con, exp)):  # event contracts: re-mark / settle
            db.event(con, "INFO", "PREDICTION", f"Event contract {r['symbol']} resolved {r['result'].upper()}",
                     r, exp["id"])
        option_syms = [s for s in ledger.positions(con, exp["id"]) if options.is_option(s)]
    expired = [s for s in option_syms if options.parse(s)["expiry"] <= market_calendar.market_date()]
    with db.session() as con:
        fut_syms = [s for s in ledger.positions(con, exp["id"]) if futures.is_future(s)]
        perp_syms = [s for s in ledger.positions(con, exp["id"]) if perps.is_perp(s)]
    try:
        pq = perps.quotes_for(perp_syms) if perp_syms else {}
    except Exception:
        pq = {}   # Hyperliquid unreachable this minute: the last marks stand, exits retry next minute
    fut_open = futures.session_open(now)
    if not market_open:
        symbols = [s for s in symbols if assets.is_crypto(s)] + sorted({options.data_symbol(options.parse(s)["underlying"])
                                                                        for s in expired})
        if fut_open:
            symbols += [futures.data_symbol(s) for s in fut_syms]
        if not symbols and not perp_syms:
            return
    quotes, _ = marketdata.fetch_quotes(symbols)
    enabled = config.cfg().get("enabled")
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp:
            return
        plan = engine.active_plan(con, exp)
        ledger.upsert_marks(con, quotes)
        fq = futures.quotes_for(fut_syms, quotes)
        ledger.upsert_marks(con, fq)
        if fq and fut_open:  # futures stops and margin calls run like the broker's, even when the bot is paused
            for hit in engine.run_future_exits(con, exp, plan, fq):
                db.event(con, "WARN", "FUTURES", f"Futures {hit['reason']}: {hit['symbol']}",
                         {"status": hit["order"]["status"]}, exp["id"])
        if pq:  # Hyperliquid perps trade 24/7; liquidation and stops run like the exchange's, even when paused
            ledger.upsert_marks(con, pq)
            for hit in engine.run_perp_exits(con, exp, plan, pq):
                db.event(con, "WARN", "PERPS", f"Perp exit {hit['symbol']}: {hit['reason']}",
                         {"status": hit["order"]["status"]}, exp["id"])
                notify.send("Perp position closed", f"{hit['symbol']}: {hit['reason']}", tags="rotating_light")
        for f in perps.accrue_funding(con, exp["id"]) if perp_syms else []:
            db.event(con, "INFO", "FUNDING", f"Hyperliquid funding {f['symbol']}: ${-f['paid']:+,.4f} over "
                     f"{f['hours']} hour(s)", f, exp["id"])
        if option_syms and market_open:
            options.mark_positions(con, option_syms, quotes)
        if option_syms and (enabled or expired):
            for hit in engine.run_option_exits(con, exp, plan, quotes):
                db.event(con, "INFO", "OPTION", f"Option exit {hit['symbol']}: {hit['reason']}", {}, exp["id"])
        for o in orders.process(con, exp, plan, quotes, market_open):  # your own limit/stop orders run even when paused
            db.event(con, "INFO", "ORDER", f"Order {o['id']}: {o['status']}", o, exp["id"])
            if o["status"] == "FILLED":
                notify.send("Your order filled", o.get("message") or "", tags="white_check_mark")
        for r in orders.run_recurring(con, exp, plan, quotes, market_open):
            db.event(con, "INFO", "RECURRING", f"Recurring buy {r['symbol']}: {r['status']}", r, exp["id"])
        if enabled and market_open:
            for o in engine.process_queued(con, exp, plan, quotes):
                db.event(con, "INFO", "PAPER_ORDER", f"Queued order {o['id']}: {o['status']}", o, exp["id"])
        for day in engine.accrue_daily(con, exp):
            db.event(con, "INFO", "MARGIN", f"Margin interest / borrow fees charged for {day}", {}, exp["id"])
        for hit in engine.margin_check(con, exp, plan, quotes):  # the broker enforces this even when paused
            db.event(con, "WARN", "MARGIN_CALL", f"Margin call: {hit['side']} {hit['symbol']}",
                     {"status": hit["order"]["status"]}, exp["id"])
            notify.send("Margin call", f"{hit['side']} {hit['symbol']}: {hit['order']['message']}", tags="rotating_light",
                        priority="high")
        if enabled:
            for hit in engine.run_protective_exits(con, exp, plan, quotes):
                db.event(con, "WARN", "STOP_LOSS", f"Stop-loss {hit['symbol']} @ ${hit['price']:,.2f}",
                         {"order": hit["order"]["status"]}, exp["id"])
                notify.send(f"Stop-loss: sold {hit['symbol']}", hit["order"]["message"], tags="warning", priority="high")
        if not enabled:
            from . import rules
            for hit in rules.protective_exits(ledger.positions(con, exp["id"]), quotes, plan["params"]):
                key = f"{market_calendar.market_date()}:{hit['symbol']}"
                if key not in _paused_stop_warned:
                    _paused_stop_warned.add(key)
                    db.event(con, "WARN", "STOP_LOSS", f"{hit['symbol']} is below its stop, but automation is paused "
                             "so nothing was sold", hit, exp["id"])
        last = _last_snapshot.get(exp["id"])
        if not last or now - last >= SNAPSHOT_EVERY:
            ledger.snapshot(con, exp["id"], ledger.portfolio(con, exp["id"]), "tick")
            benchmarks.mark(con, exp["id"], quotes)
            _last_snapshot[exp["id"]] = now
        else:
            benchmarks.mark(con, exp["id"], quotes, snapshot=False)


def _collected_today(label: str) -> bool:
    today = market_calendar.market_date()
    with db.session() as con:
        rows = con.execute("SELECT ts FROM data_collections WHERE trigger=? AND status='OK' ORDER BY id DESC LIMIT 5",
                           (label,)).fetchall()
    return any(market_calendar.market_date(datetime.fromisoformat(r["ts"])) == today for r in rows)


def _evidence_symbols() -> list[str]:
    syms = set(config.cfg()["watchlist"])
    with db.session() as con:
        exp = engine.active_experiment(con)
        if exp:
            syms |= set(ledger.positions(con, exp["id"]))
    return sorted(syms)


def collection_due(now: datetime | None = None) -> str | None:
    now = now or config.now_utc()
    d = market_calendar.market_date(now)
    bounds = market_calendar.session(d)
    if not bounds:
        return None
    local = now.astimezone(config.ET)
    if local.hour >= 8 and now < bounds[0] and not _collected_today("pre-market"):
        return "pre-market"
    if now >= bounds[1] + timedelta(minutes=30) and not _collected_today("post-market"):
        return "post-market"
    return None


def close_report_due(now: datetime | None = None) -> int | None:
    """Experiment id needing today's report (after the post-market collection)."""
    now = now or config.now_utc()
    d = market_calendar.market_date(now)
    bounds = market_calendar.session(d)
    if not bounds or now < bounds[1] + timedelta(minutes=30) or not _collected_today("post-market"):
        return None
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp or datetime.fromisoformat(exp["created_at"]) >= bounds[1]:
            return None
        done = con.execute("SELECT 1 FROM daily_reports WHERE experiment_id=? AND market_date=?",
                           (exp["id"], d.isoformat())).fetchone()
    return None if done else exp["id"]


def closing_marks(exp_id: int) -> None:
    with db.session() as con:
        symbols = _symbols_to_mark(con, exp_id)
    quotes, _ = marketdata.fetch_quotes(symbols)
    with db.session() as con:
        ledger.upsert_marks(con, quotes)
        ledger.snapshot(con, exp_id, ledger.portfolio(con, exp_id), "close")
        benchmarks.mark(con, exp_id, quotes)


async def _guard(name: str, fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as exc:
        log.exception("%s failed", name)
        try:
            with db.session() as con:
                db.event(con, "ERROR", "SCHEDULER", f"{name} failed", {"error": str(exc)[:400]})
        except Exception:
            pass


def cycle_allowed(now: datetime) -> bool:
    """Stock hours for every portfolio (except the last 5 minutes); around the clock for crypto-trading portfolios."""
    bounds = market_calendar.session(market_calendar.market_date(now))
    if market_calendar.is_open(now):
        return not (bounds and now > bounds[1] - timedelta(minutes=5))
    with db.session() as con:
        exp = engine.active_experiment(con)
    return bool(exp and (exp.get("focus") or "crypto") in ("crypto", "balanced", "hyperliquid"))


async def cycle_loop() -> None:
    while True:
        try:
            c = config.cfg()
            now = config.now_utc()
            # cycle_minutes is start-to-start: "every 15 minutes" means a new analysis begins every 15 minutes.
            last = pipeline.state().get("last_cycle_started_at")
            due = not last or now - datetime.fromisoformat(last) >= timedelta(minutes=int(c["cycle_minutes"]))
            if c.get("enabled") and due and not pipeline.busy() and cycle_allowed(now):
                # After a reboot the bot can come up before the local model server: wait for it instead of failing.
                if await asyncio.to_thread(llm.ready):
                    await _guard("analysis cycle", pipeline.run_cycle, "scheduled")
                else:
                    log.info("waiting for the local model server (Ollama) before the next cycle")
        except Exception:
            log.exception("cycle loop")
        await asyncio.sleep(30)


def report_tick() -> None:
    """Write Daily Analysis reports between trading cycles (small model, a few at a time)."""
    if pipeline.busy():
        return
    for sym, x in daily.pending_reports(limit=3):
        if pipeline.busy():
            return
        try:
            daily.write_report(sym, x)
        except Exception as exc:
            log.warning("report %s failed: %s", sym, exc)


async def report_loop() -> None:
    while True:
        await asyncio.sleep(90)
        await _guard("daily analysis reports", report_tick)
        await _guard("crypto report", crypto_report_tick)
        await _guard("buzz", buzz_tick)
        await _guard("daily wrap", daily_wrap_tick)


def daily_wrap_tick() -> None:
    """Once a day at daily_wrap_hour_et (Eastern): the 24-hour wrap, when the models are free."""
    if daily_wrap.building() or pipeline.busy() or crypto_report.building():
        return
    if daily_wrap.due(int(config.cfg().get("daily_wrap_hour_et", 20))):
        daily_wrap.refresh()


def buzz_tick() -> None:
    """Measure the Buzz table every buzz_minutes (network only, no models); in between, while no trading cycle is
    using the models, the local model reads a few coins' chatter at a time."""
    if buzz.building():
        return
    if buzz.due(int(config.cfg().get("buzz_minutes", 120))):
        buzz.refresh()
    elif not pipeline.busy():
        if not buzz.read_pending(3, busy=pipeline.busy) and minutes_to_next_cycle() >= DEEP_READ_ROOM_MINUTES:
            deep.read_pending(1, busy=pipeline.busy)   # the long daily read of one coin, if it fits before the next cycle


DEEP_READ_ROOM_MINUTES = 6   # a deep read takes a few minutes with the big model; don't start one right before a cycle


def minutes_to_next_cycle() -> float:
    c = config.cfg()
    last = pipeline.state().get("last_cycle_started_at")
    if not c.get("enabled") or not last:
        return 999.0
    nxt = datetime.fromisoformat(last) + timedelta(minutes=int(c["cycle_minutes"]))
    return (nxt - config.now_utc()).total_seconds() / 60


CRYPTO_RETRY_SECONDS = 600
_crypto_retry_at = 0.0


def crypto_report_tick() -> None:
    """Rebuild the all-coin Crypto Report every crypto_report_minutes. The math runs any time; the AI write-up
    waits until no trading cycle is using the models."""
    global _crypto_retry_at
    if crypto_report.building():
        return
    if crypto_report.due(int(config.cfg().get("crypto_report_minutes", 120))):
        if time.time() < _crypto_retry_at:
            return
        busy = pipeline.busy()
        try:
            crypto_report.refresh(with_ai=not busy, cycle_running=busy)
        except Exception:
            # usually CoinGecko's free tier refusing: retrying every tick keeps it refusing, so wait a while
            _crypto_retry_at = time.time() + CRYPTO_RETRY_SECONDS
            raise
        return
    if not pipeline.busy():
        crypto_report.narrate_pending()


async def screenshot_loop() -> None:
    """New pictures in the Brain's Shared Images folder -> a checked portfolio (image_import.watch_tick)."""
    while True:
        await _guard("screenshot folder", image_import.watch_tick)
        await asyncio.sleep(10)


async def market_loop() -> None:
    while True:
        await _guard("market tick", market_tick)
        await asyncio.sleep(60)


async def evidence_loop() -> None:
    if not evidence.latest():
        await _guard("startup collection", evidence.collect_and_store, evidence.collection_label(), _evidence_symbols())
    else:
        last = evidence.latest()
        if market_calendar.market_date(datetime.fromisoformat(last["ts"])) != market_calendar.market_date():
            await _guard("startup collection", evidence.collect_and_store, evidence.collection_label(),
                         _evidence_symbols())
    while True:
        label = collection_due()
        if label:
            await _guard(f"{label} collection", evidence.collect_and_store, label, _evidence_symbols())
        exp_id = close_report_due()
        if exp_id and not pipeline.busy():
            await _guard("closing marks", closing_marks, exp_id)
            report = await _guard("daily report", reports.generate, exp_id, market_calendar.market_date())
            if report:
                notify.send(f"Daily report: {report['daily_return']:+.2%}",
                            f"Equity ${report['closing_equity']:,.2f}. {report['goal_sentence']}", tags="memo")
        await asyncio.sleep(120)
