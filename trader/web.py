"""FastAPI app: JSON API + the learning dashboard. Binds to localhost only (see the service file)."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (assets, benchmarks, buzz, config, crypto_report, daily, daily_wrap, db, deep, harvest, discipline, engine, evidence, experiments, futures, goals, perps,
               ledger, market_calendar, marketdata, memory, options, orders, pipeline, plans, predictions, profiles,
               image_import, launcher, reports, rules, scheduler, timing, tools, top_trades)

STATIC = config.ROOT / "trader" / "static"
_tasks: list[asyncio.Task] = []


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    if not config.config_path().exists():
        config.save_cfg(config.DEFAULTS)
    scheduler.recover_interrupted()
    _tasks.extend(asyncio.create_task(f()) for f in
                  (scheduler.cycle_loop, scheduler.market_loop, scheduler.evidence_loop, scheduler.report_loop,
                   scheduler.screenshot_loop))
    yield
    for t in _tasks:
        t.cancel()


app = FastAPI(title="TheBrain AI Paper Trader", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _j(value, default=None):
    try:
        return json.loads(value) if value else default
    except (TypeError, json.JSONDecodeError):
        return default


def ui_version() -> str:
    """Changes whenever the screen's files change (a deploy); an open window compares it and reloads itself."""
    return str(max(int((STATIC / n).stat().st_mtime) for n in ("index.html", "app.css", "app.js")))


@app.get("/", response_class=HTMLResponse)
def home():
    """Serve the page with version-stamped asset URLs so a new deploy is never hidden by the cache."""
    html = (STATIC / "index.html").read_text()
    for name in ("app.css", "app.js"):
        stamp = int((STATIC / name).stat().st_mtime)
        html = html.replace(f"/static/{name}", f"/static/{name}?v={stamp}")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/api/state")
def api_state() -> dict:
    c = config.cfg()
    st = pipeline.state()
    last = st.get("last_cycle_started_at")
    nxt = None
    if c.get("enabled"):
        base = datetime.fromisoformat(last) + timedelta(minutes=int(c["cycle_minutes"])) if last else config.now_utc()
        crypto_24_7 = scheduler.cycle_allowed(config.now_utc()) and not market_calendar.is_open()
        opens = market_calendar.next_open() if not (market_calendar.is_open() or crypto_24_7) else config.now_utc()
        nxt = max(base, opens).isoformat()
    return {**st, "enabled": bool(c.get("enabled")), "market": market_calendar.status(), "next_cycle_at": nxt,
            "server_time": config.now_iso(), "cycle_eta": pipeline.eta(), "ui_version": ui_version()}


def _series(con, exp_id: int) -> dict:
    bot = db.rows(con, "SELECT ts, equity FROM portfolio_snapshots WHERE experiment_id=? ORDER BY ts", (exp_id,))
    out = {"bot": bot}
    for name in benchmarks.NAMES:
        out[name] = db.rows(con, "SELECT ts, equity FROM benchmark_snapshots WHERE experiment_id=? AND name=? ORDER BY ts",
                            (exp_id, name))
    step = max(1, len(bot) // 600)  # keep the chart light
    return {k: v[::step] + ([v[-1]] if v and (len(v) - 1) % step else []) for k, v in out.items()}


def _decision_public(d: dict) -> dict:
    d = dict(d)
    for k in ("proposal_json", "verdict_json", "rules_json"):
        d[k.replace("_json", "")] = _j(d.pop(k, None))
    return d


@app.get("/api/status")
def api_status() -> dict:
    c = config.cfg()
    with db.session() as con:
        exp = engine.active_experiment(con)
        out: dict = {"config": {k: c[k] for k in ("watchlist", "cycle_minutes", "enabled", "data_provider", "models",
                                                  "ntfy_url", "sec_contact", "daily_lesson", "daily_trade_limit", "screenshot_auto",
                                                  "screenshot_autostart", "screenshot_goal_pct", "screenshot_goal_days")},
                     "tools": tools.state(), "state": api_state(), "rules_version": config.rules()["version"],
                     "experiment": None, "screenshots": image_import.auto_status()}
        last_data = db.row(con, "SELECT id, ts, trigger, status, source_health, error FROM data_collections "
                                "ORDER BY id DESC LIMIT 1")
        if last_data:
            last_data["source_health"] = _j(last_data["source_health"], {})
        out["last_collection"] = last_data
        out["events"] = db.rows(con, "SELECT * FROM events ORDER BY id DESC LIMIT 40")
        if not exp:
            out["archived"] = db.rows(con, "SELECT id, name, created_at, archived_at, starting_equity FROM experiments "
                                           "ORDER BY id DESC")
            return out
        plan = engine.active_plan(con, exp)
        pf = ledger.portfolio(con, exp["id"])
        ctx = engine.build_context(con, exp, plan, None)  # buying power exactly as the rules engine computes it
        pf["buying_power"] = {"crypto": round(rules.buying_power(ctx, "CRYPTOCURRENCY"), 2),
                              "stocks": round(rules.buying_power(ctx, "EQUITY"), 2)}
        pf["account_label"] = config.rules()["account_modes"][exp["account_mode"]]["label"]
        today = market_calendar.market_date()
        snaps = ledger.equity_series(con, exp["id"])
        goal = goals.metrics(exp["starting_equity"], pf["equity"], exp["target_value"], exp["target_date"],
                             exp["created_at"], snaps)
        day_open = ledger.day_open_equity(con, exp["id"], today)
        bench = {n: {"label": benchmarks.NAMES[n], "equity": benchmarks.equity(n, s),
                     "return": benchmarks.equity(n, s) / s["start_equity"] - 1, "pending": n == "spy_hold" and s["entry_price"] is None}
                 for n, s in benchmarks.load(con, exp["id"]).items()}
        stops = {s: v["stop"] for s, v in discipline.stop_levels(
            con, exp["id"], {p["symbol"]: p for p in pf["positions"]}, plan["params"]["stop_loss_pct"]).items()}
        types = {s: m.get("instrument_type") for s, m in ledger.marks(con, [p["symbol"] for p in pf["positions"]]).items()}
        for p in pf["positions"]:
            p["asset_class"] = assets.asset_class(p["symbol"], types.get(p["symbol"]))
        pf["allocation"] = assets.allocation(pf["cash"], pf["positions"], types)
        decisions = [_decision_public(d) for d in db.rows(con, "SELECT * FROM decisions WHERE experiment_id=? "
                                                                "ORDER BY id DESC LIMIT 25", (exp["id"],))]
        orders = db.rows(con, "SELECT o.id, o.ts, o.symbol, o.side, o.qty, o.price, o.notional, o.status, o.reason, "
                              "o.trigger, o.realized_pnl, o.filled_at, o.settles_on, o.cost_bps, o.quote_price, "
                              "o.decision_id, d.plain_english AS explanation FROM orders o LEFT JOIN decisions d "
                              "ON d.id=o.decision_id WHERE o.experiment_id=? ORDER BY o.id DESC LIMIT 300",
                         (exp["id"],))
        filled = [o for o in orders if o["status"] == "FILLED"]
        pnl = {"total": pf["equity"] - exp["starting_equity"],
               "total_pct": pf["equity"] / exp["starting_equity"] - 1 if exp["starting_equity"] else 0,
               "realized": sum(o["realized_pnl"] or 0 for o in filled), "unrealized": pf["unrealized_pnl"],
               "trading_costs": sum(abs(o["price"] - (o["quote_price"] or o["price"])) * o["qty"] for o in filled),
               "trades": len(filled), "wins": sum(1 for o in filled if (o["realized_pnl"] or 0) > 0),
               "losses": sum(1 for o in filled if (o["realized_pnl"] or 0) < 0)}
        preds = db.rows(con, "SELECT prediction, actual FROM predictions WHERE experiment_id=? AND actual IS NOT NULL "
                             "AND actual!='ERROR'", (exp["id"],))
        last_plan = con.execute("SELECT id, started_at, finished_at, plan_json FROM cycles WHERE experiment_id=? AND "
                                "plan_json IS NOT NULL ORDER BY started_at DESC LIMIT 1", (exp["id"],)).fetchone()
        out.update({
            "latest_plan": ({**_j(last_plan["plan_json"], {}), "cycle_id": last_plan["id"],
                             "finished_at": last_plan["finished_at"]} if last_plan else None),
            "experiment": exp, "plan": plan, "portfolio": pf, "goal": goal, "goal_sentence": goals.describe(goal),
            "today": {"market_date": today.isoformat(), "day_open_equity": day_open,
                      "change": pf["equity"] - day_open if day_open else None,
                      "trades_used": ledger.filled_trades_today(con, exp["id"], today),
                      "trades_allowed": plan["params"]["max_trades_per_day"]},
            "benchmarks": bench, "stops": stops, "decisions": decisions, "orders": orders, "pnl": pnl,
            "series": _series(con, exp["id"]),
            "predictions": {"count": len(preds), "correct": sum(p["prediction"] == p["actual"] for p in preds)},
            "reports": db.rows(con, "SELECT market_date, created_at FROM daily_reports WHERE experiment_id=? "
                                    "ORDER BY market_date DESC LIMIT 30", (exp["id"],)),
            "archived": db.rows(con, "SELECT id, name, created_at, archived_at, starting_equity FROM experiments "
                                     "WHERE status='archived' ORDER BY id DESC"),
        })
    return out


# ----------------------------------------------------------------------------- controls
@app.post("/api/start")
def api_start() -> dict:
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp:
            raise HTTPException(409, "Create an experiment first")
        c = config.cfg()
        c["enabled"] = True
        config.save_cfg(c)
        db.event(con, "INFO", "CONTROL", "Automation started", {}, exp["id"])
        experiments.log(con, exp["id"], "user", "started", None, None)
    return {"ok": True}


@app.post("/api/pause")
def api_pause() -> dict:
    c = config.cfg()
    c["enabled"] = False
    config.save_cfg(c)
    with db.session() as con:
        exp = engine.active_experiment(con)
        db.event(con, "INFO", "CONTROL", "Automation paused" + (" (current cycle will finish without trading)"
                                                                 if pipeline.busy() else ""), {}, exp and exp["id"])
        if exp:
            experiments.log(con, exp["id"], "user", "paused", None, None)
    return {"ok": True, "cycle_running": pipeline.busy()}


@app.get("/api/models")
def api_models() -> dict:
    """Models installed in Ollama, so each pipeline step can be switched from the Pro tab."""
    base = config.cfg()["ollama_url"].rsplit("/api/", 1)[0]
    try:
        tags = marketdata.http_json(base + "/api/tags", timeout=10).get("models", [])
        installed = [{"name": m["name"], "size_gb": round(m.get("size", 0) / 1e9, 1)} for m in tags]
    except Exception:
        installed = []
    return {"installed": installed, "assigned": config.cfg()["models"],
            "stages": {"extractor": "Steps 4-5: reads the news and looks at charts (needs a vision model for charts)",
                       "analyst": "Step 6: strategist (plans the trades)", "critic": "Step 7: critic (reviews each step)",
                       "coach": "Daily lesson writer"}}


class ConfigUpdate(BaseModel):
    models: dict[str, str] | None = None
    tools: dict[str, bool] | None = None
    watchlist: list[str] | None = None
    cycle_minutes: int | None = None
    ntfy_url: str | None = None
    sec_contact: str | None = None
    daily_lesson: bool | None = None
    daily_trade_limit: int | None = None
    screenshot_auto: bool | None = None
    screenshot_autostart: bool | None = None
    screenshot_goal_pct: float | None = None
    screenshot_goal_days: int | None = None


@app.post("/api/config")
def api_config(update: ConfigUpdate) -> dict:
    c = config.cfg()
    payload = update.model_dump(exclude_none=True)
    if "watchlist" in payload:
        wl = []
        for s in payload["watchlist"]:
            s = s.strip().upper()
            if s and experiments.SYMBOL_RE.match(s) and s not in wl:
                wl.append(s)
        if not wl:
            raise HTTPException(400, "Watchlist needs at least one valid symbol")
        payload["watchlist"] = wl[:15]
    if "cycle_minutes" in payload:
        payload["cycle_minutes"] = max(15, min(240, int(payload["cycle_minutes"])))
    if "daily_trade_limit" in payload and not 1 <= payload["daily_trade_limit"] <= 20:
        raise HTTPException(400, "Daily trade limit must be between 1 and 20")
    if "screenshot_goal_pct" in payload and not 0 < payload["screenshot_goal_pct"] <= 500:
        raise HTTPException(400, "Goal gain must be between 0% and 500%")
    if "screenshot_goal_days" in payload and not 1 <= payload["screenshot_goal_days"] <= 365:
        raise HTTPException(400, "Goal days must be between 1 and 365")
    if "tools" in payload:
        payload["tools"] = {**(c.get("tools") or {}), **{k: bool(v) for k, v in payload["tools"].items() if k in tools.TOOLS}}
    if "models" in payload:
        installed = {m["name"] for m in api_models()["installed"]}
        bad = [v for k, v in payload["models"].items() if k not in config.DEFAULT_MODELS or v not in installed]
        if bad:
            raise HTTPException(400, f"Not an installed model or unknown step: {bad}")
        payload["models"] = {**c["models"], **payload["models"]}
    if "ntfy_url" in payload and payload["ntfy_url"] and not payload["ntfy_url"].startswith(("http://", "https://")):
        raise HTTPException(400, "ntfy URL must start with http:// or https://")
    c.update(payload)
    config.save_cfg(c)
    with db.session() as con:
        db.event(con, "INFO", "CONFIG", "Settings updated", payload)
    return {"ok": True}


@app.post("/api/run")
async def api_run() -> dict:
    if pipeline.busy():
        raise HTTPException(409, "A cycle is already running")
    asyncio.get_running_loop().run_in_executor(None, pipeline.run_cycle, "manual")
    await asyncio.sleep(0.2)
    return {"ok": True, "message": "Analysis started; it takes a few minutes."}


@app.post("/api/collect")
async def api_collect() -> dict:
    ev = await asyncio.to_thread(evidence.collect_and_store, "manual", scheduler._evidence_symbols())
    return {"ok": True, "health": evidence.health(ev)}


# ----------------------------------------------------------------------------- experiments & plans
def _require_paused() -> None:
    if config.cfg().get("enabled"):
        raise HTTPException(409, "Pause automation first")
    if pipeline.busy():
        raise HTTPException(409, "An analysis cycle is still running; wait for it to finish")


def _quotes_for(payload: dict) -> dict:
    return launcher.quotes_for(payload)


@app.get("/api/plans/templates")
def api_templates() -> dict:
    book = config.rules()
    return {"templates": plans.all_templates(), "default_target_date": experiments.default_target_date().isoformat(),
            "bond_etfs": book["bond_etfs"][:8], "popular_crypto": book["crypto"]["popular"]}


@app.post("/api/experiments/preview")
async def api_preview(payload: dict = Body(...)) -> dict:
    quotes = await asyncio.to_thread(_quotes_for, payload)
    try:
        pv = experiments.preview(payload, quotes)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    pv["all_plans"] = plans.all_templates(pv["goal"])
    return pv


async def _start_portfolio(payload: dict, start: bool, analyze_now: bool, profile_id: int | None = None) -> dict:
    """Create a portfolio run. Works while another one runs: automation is paused for the switch."""
    if pipeline.busy():
        raise HTTPException(409, "The bot is in the middle of an analysis (a few minutes). Try again shortly.")
    quotes = await asyncio.to_thread(launcher.quotes_for, payload)
    try:
        return launcher.launch(payload, quotes, start, analyze_now, profile_id)
    except launcher.Busy as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/experiments")
async def api_create(payload: dict = Body(...)) -> dict:
    return await _start_portfolio(payload, bool(payload.get("start")), bool(payload.get("analyze_now")))


@app.post("/api/portfolio/from-images")
def api_from_images(payload: dict = Body(...)) -> dict:
    """Start reading Robinhood screenshots with the local vision model: {images: [data URL or base64, ...]}."""
    try:
        return image_import.start(payload.get("images") or [])
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/portfolio/from-folder")
def api_from_folder() -> dict:
    """Read the new pictures in the Brain's Desktop/Shared Images folder."""
    try:
        return image_import.start_from_folder()
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/portfolio/auto-build")
def api_auto_build() -> dict:
    """The automatic screenshot pipeline's latest outcome (used by the app and the Mac's send script)."""
    return image_import.auto_status()


@app.get("/api/portfolio/from-images/{job_id}")
def api_from_images_status(job_id: str) -> dict:
    try:
        return image_import.status(job_id)
    except KeyError:
        raise HTTPException(404, "That screenshot job has expired; add the screenshots again")


@app.get("/api/profiles")
def api_profiles() -> list[dict]:
    with db.session() as con:
        return profiles.list_all(con)


@app.post("/api/profiles")
def api_profile_save(payload: dict = Body(...)) -> dict:
    try:
        with db.session() as con:
            pid = profiles.save(con, payload, payload.get("id"))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "id": pid}


@app.delete("/api/profiles/{profile_id}")
def api_profile_delete(profile_id: int) -> dict:
    with db.session() as con:
        profiles.delete(con, profile_id)
    return {"ok": True}


@app.post("/api/profiles/{profile_id}/run")
async def api_profile_run(profile_id: int) -> dict:
    try:
        with db.session() as con:
            payload = profiles.run_payload(con, profile_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    return await _start_portfolio(payload, True, True, profile_id)


@app.post("/api/stop")
def api_stop() -> dict:
    """Stop the running portfolio: pause and archive it (history kept), so the app asks what to run next."""
    if pipeline.busy():
        raise HTTPException(409, "The bot is in the middle of an analysis (about 2 minutes). Try again shortly.")
    c = config.cfg()
    c["enabled"] = False
    config.save_cfg(c)
    with db.session() as con:
        exp = engine.active_experiment(con)
        if exp:
            experiments.archive(con, exp["id"], "user", reason="Stopped by user")
            db.event(con, "INFO", "CONTROL", "Portfolio stopped and archived", {}, exp["id"])
    return {"ok": True}


@app.get("/api/experiments")
def api_experiments() -> list[dict]:
    with db.session() as con:
        return db.rows(con, "SELECT * FROM experiments ORDER BY id DESC")


@app.get("/api/experiments/{exp_id}/export")
def api_export(exp_id: int):
    with db.session() as con:
        if not db.row(con, "SELECT id FROM experiments WHERE id=?", (exp_id,)):
            raise HTTPException(404, "No such experiment")
        data = experiments.export(con, exp_id)
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="experiment-{exp_id}.json"'})


@app.get("/api/experiments/{exp_id}/orders.csv")
def api_orders_csv(exp_id: int):
    with db.session() as con:
        rows = db.rows(con, "SELECT id, ts, filled_at, symbol, side, status, qty, price, notional, cost_bps, "
                            "realized_pnl, trigger, settles_on, reason FROM orders WHERE experiment_id=? ORDER BY id",
                       (exp_id,))
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="orders-{exp_id}.csv"'})


@app.post("/api/experiments/{exp_id}/holdings")
async def api_holdings_change(exp_id: int, payload: dict = Body(...)) -> dict:
    """Pause, edit your stocks/bonds/crypto/cash, then press Start: {holdings: [...], cash, preview?}. The changes are
    transfers at today's prices (not trades), and the next Start re-analyzes right away with the new holdings."""
    preview = bool(payload.get("preview"))
    if "cash" not in payload:
        raise HTTPException(400, "Include the cash amount (0 if none)")
    if not preview:
        _require_paused()
    quotes = await asyncio.to_thread(_quotes_for, payload)
    with db.session() as con:
        try:
            out = experiments.adjust_holdings(con, exp_id, payload, quotes, dry_run=preview)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not preview:
            db.event(con, "INFO", "HOLDINGS", f"You changed the holdings: net transfer ${out['net_transfer']:+,.2f}",
                     {"changes": out["changes"], "cash_change": out["cash_change"]}, exp_id)
    if not preview:
        with pipeline._state_lock:
            pipeline.STATE["last_cycle_started_at"] = None  # analyze the new holdings as soon as you press Start
    return out


@app.post("/api/experiments/{exp_id}/account")
def api_account_mode(exp_id: int, payload: dict = Body(...)) -> dict:
    if pipeline.busy():
        raise HTTPException(409, "An analysis cycle is running; try again in a few minutes")
    with db.session() as con:
        try:
            out = experiments.change_account_mode(con, exp_id, str(payload.get("account_mode")))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        db.event(con, "INFO", "ACCOUNT", f"Account type changed to: {out['label']}", out, exp_id)
    return out


@app.post("/api/experiments/{exp_id}/goal")
def api_goal_change(exp_id: int, payload: dict = Body(...)) -> dict:
    """Change the target of a running portfolio. {target_value, target_date, preview?}. Allowed while running
    (the risk dial reads the goal at the start of each cycle), but not in the middle of one."""
    preview = bool(payload.get("preview"))
    if not preview and pipeline.busy():
        raise HTTPException(409, "An analysis cycle is running; try again in a few minutes")
    with db.session() as con:
        try:
            out = experiments.change_goal(con, exp_id, payload.get("target_value"), payload.get("target_date"),
                                          dry_run=preview)
        except (ValueError, TypeError) as exc:
            raise HTTPException(400, str(exc))
        if not preview:
            db.event(con, "INFO", "GOAL", f"Goal changed: {out['summary']}", payload, exp_id)
    return out


@app.post("/api/experiments/{exp_id}/plan/preview")
def api_plan_preview(exp_id: int, payload: dict = Body(...)) -> dict:
    with db.session() as con:
        try:
            return experiments.plan_change_impact(con, exp_id, payload.get("template", "moderate"),
                                                  {"max_trades_per_day": payload.get("max_trades_per_day")})
        except ValueError as exc:
            raise HTTPException(400, str(exc))


@app.post("/api/experiments/{exp_id}/plan")
def api_plan_change(exp_id: int, payload: dict = Body(...)) -> dict:
    _require_paused()
    with db.session() as con:
        try:
            pid = experiments.change_plan(con, exp_id, payload.get("template", "moderate"),
                                          {"max_trades_per_day": payload.get("max_trades_per_day")})
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        db.event(con, "INFO", "PLAN", f"Plan changed to {payload.get('template')} (version {pid})", payload, exp_id)
    return {"ok": True, "plan_version_id": pid}


# ----------------------------------------------------------------------------- learning views
@app.get("/api/decisions/{decision_id}")
def api_decision(decision_id: int) -> dict:
    with db.session() as con:
        d = db.row(con, "SELECT * FROM decisions WHERE id=?", (decision_id,))
        if not d:
            raise HTTPException(404, "No such decision")
        d = _decision_public(d)
        d["order"] = db.row(con, "SELECT * FROM orders WHERE id=?", (d["order_id"],)) if d.get("order_id") else None
        runs = db.rows(con, "SELECT stage, model, output_json, duration_s, status, error, tokens_in, tokens_out, num_ctx FROM model_runs WHERE cycle_id=? "
                            "ORDER BY id", (d["cycle_id"],))
        for r in runs:
            r["output"] = _j(r.pop("output_json"))
        d["model_runs"] = runs
        cyc = db.row(con, "SELECT evidence_snapshot FROM cycles WHERE id=?", (d["cycle_id"],))
        d["evidence"] = (_j(cyc["evidence_snapshot"], {}) or {}).get("compact") if cyc else None
        pl = plans.load_version(con, d.get("plan_version_id"))
        d["plan"] = {"label": pl["label"], "version": pl["version"], "params": pl["params"]} if pl else None
    return d


@app.get("/api/chart/{symbol}")
async def api_chart(symbol: str) -> dict:
    symbol = symbol.upper()
    q = marketdata.cached(symbol)
    if not q:
        quotes, errors = await asyncio.to_thread(marketdata.fetch_quotes, [symbol])
        q = quotes.get(symbol)
        if not q:
            raise HTTPException(404, errors.get(symbol, "No data"))
    with db.session() as con:
        exp = engine.active_experiment(con)
        orders = db.rows(con, "SELECT filled_at ts, side, price, qty, trigger FROM orders WHERE experiment_id=? AND "
                              "symbol=? AND status='FILLED' ORDER BY id", (exp["id"] if exp else -1, symbol))
        pos = ledger.positions(con, exp["id"]).get(symbol) if exp else None
        plan = engine.active_plan(con, exp) if exp else None
        stop = (discipline.stop_levels(con, exp["id"], {symbol: pos}, plan["params"]["stop_loss_pct"])[symbol]["stop"]
                if pos and plan else None)
    return {"symbol": symbol, "name": q.get("name"), "bars": q["bars"][-130:], "orders": orders,
            "avg_cost": pos["avg_cost"] if pos else None, "stop": stop, "price": q.get("price"),
            "quote_ts": q.get("quote_ts")}


@app.post("/api/predictions")
def api_prediction(payload: dict = Body(...)) -> dict:
    pred = str(payload.get("prediction", "")).upper()
    st = pipeline.state()
    if pred not in ("BUY", "SELL", "HOLD"):
        raise HTTPException(400, "Pick BUY, SELL or HOLD")
    if not st.get("cycle_id"):
        raise HTTPException(409, "No cycle is running right now")
    with db.session() as con:
        exp = engine.active_experiment(con)
        con.execute("INSERT OR REPLACE INTO predictions(experiment_id,cycle_id,ts,prediction) VALUES(?,?,?,?)",
                    (exp["id"], st["cycle_id"], config.now_iso(), pred))
    return {"ok": True, "cycle_id": st["cycle_id"]}


@app.get("/api/experiments/{exp_id}/reports")
def api_reports(exp_id: int) -> list[dict]:
    with db.session() as con:
        rows = db.rows(con, "SELECT * FROM daily_reports WHERE experiment_id=? ORDER BY market_date DESC", (exp_id,))
    return [{"market_date": r["market_date"], "created_at": r["created_at"], "report": _j(r["report_json"]),
             "lesson": _j(r["lesson"])} for r in rows]


@app.post("/api/reports/today")
async def api_report_today() -> dict:
    d = market_calendar.market_date()
    if not market_calendar.is_trading_day(d):
        raise HTTPException(409, "Today isn't a trading day")
    with db.session() as con:
        exp = engine.active_experiment(con)
    if not exp:
        raise HTTPException(409, "No active experiment")
    return await asyncio.to_thread(reports.generate, exp["id"], d, True)


# ----------------------------------------------------------------------------- your own trades
def _active_or_409(con) -> tuple[dict, dict]:
    exp = engine.active_experiment(con)
    if not exp:
        raise HTTPException(409, "Start a portfolio first")
    return exp, engine.active_plan(con, exp)


def _norm(symbol: str, asset: str | None = None) -> str:
    sym = str(symbol or "").strip().upper()
    if asset == "crypto" or (sym.removesuffix("-USD") in config.rules()["crypto"]["robinhood_us_coins"]
                             and not sym.endswith("-USD") and asset != "stocks"):
        sym = assets.normalize(sym, "crypto")
    return sym


@app.get("/api/quote/{symbol}")
async def api_quote(symbol: str, asset: str | None = None) -> dict:
    sym = _norm(symbol, asset)
    quotes, errors = await asyncio.to_thread(marketdata.fetch_quotes, [sym])
    if sym not in quotes:
        raise HTTPException(404, errors.get(sym, "No price for that symbol"))
    q = marketdata.public(quotes[sym])
    q["asset_class"] = assets.asset_class(sym, q.get("instrument_type"))
    return q


@app.post("/api/orders")
async def api_order(payload: dict = Body(...)) -> dict:
    sym = _norm(payload.get("symbol", ""), payload.get("asset"))
    quotes, errors = await asyncio.to_thread(marketdata.fetch_quotes, [sym])
    with db.session() as con:
        exp, plan = _active_or_409(con)
        try:
            res = orders.submit(con, exp, plan, {**payload, "symbol": sym}, quotes.get(sym))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        db.event(con, "INFO", "ORDER", f"You placed: {res.get('message')}", {}, exp["id"])
    return {k: v for k, v in res.items() if k != "option_quote"}


@app.get("/api/orders/open")
def api_open_orders() -> list[dict]:
    with db.session() as con:
        exp = engine.active_experiment(con)
        if not exp:
            return []
        return db.rows(con, "SELECT id, ts, symbol, side, order_type, limit_price, stop_price, trail_pct, peak_price, "
                            "time_in_force, expires_on, requested_amount, requested_qty, reason FROM orders "
                            "WHERE experiment_id=? AND status='OPEN' ORDER BY id DESC", (exp["id"],))


@app.post("/api/orders/{order_id}/cancel")
def api_cancel(order_id: int) -> dict:
    with db.session() as con:
        exp, _ = _active_or_409(con)
        try:
            orders.cancel(con, exp["id"], order_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    return {"ok": True}


@app.get("/api/recurring")
def api_recurring() -> list[dict]:
    with db.session() as con:
        exp = engine.active_experiment(con)
        return db.rows(con, "SELECT * FROM recurring WHERE experiment_id=? ORDER BY id DESC", (exp["id"],)) if exp else []


@app.post("/api/recurring")
async def api_recurring_add(payload: dict = Body(...)) -> dict:
    sym = _norm(payload.get("symbol", ""), payload.get("asset"))
    quotes, errors = await asyncio.to_thread(marketdata.fetch_quotes, [sym])
    if sym not in quotes:
        raise HTTPException(400, errors.get(sym, f"No price for {sym}"))
    with db.session() as con:
        exp, _ = _active_or_409(con)
        try:
            rid = orders.add_recurring(con, exp["id"], sym, float(payload.get("amount") or 0), payload.get("frequency"))
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    return {"ok": True, "id": rid}


@app.post("/api/recurring/{rid}/toggle")
def api_recurring_toggle(rid: int) -> dict:
    with db.session() as con:
        con.execute("UPDATE recurring SET active=1-active WHERE id=?", (rid,))
    return {"ok": True}


@app.delete("/api/recurring/{rid}")
def api_recurring_delete(rid: int) -> dict:
    with db.session() as con:
        con.execute("DELETE FROM recurring WHERE id=?", (rid,))
    return {"ok": True}


@app.post("/api/options/preview")
async def api_option_preview(payload: dict = Body(...)) -> dict:
    und, right = str(payload.get("underlying", "")).upper(), "P" if str(payload.get("right", "C")).upper().startswith("P") else "C"
    quotes, errors = await asyncio.to_thread(marketdata.fetch_quotes, [options.data_symbol(und)])
    q = quotes.get(options.data_symbol(und))
    if not options.optionable(und, q):
        raise HTTPException(400, "Options are available on US stocks, ETFs and the SPX/XSP/NDX/RUT indexes")
    sp = options.spot(und, q)
    sym = options.choose_contract(und, right, sp)
    oq = await asyncio.to_thread(options.quote, sym, sp)
    oq["fee_per_contract"] = round(options.fee_per_contract(sym), 2)
    return {**oq, "describe": options.describe(sym)}


@app.post("/api/options/order")
async def api_option_order(payload: dict = Body(...)) -> dict:
    side = str(payload.get("side", "BUY")).upper()
    if side == "BUY":
        und, right = str(payload.get("underlying", "")).upper(), "P" if str(payload.get("right", "C")).upper().startswith("P") else "C"
        target, contracts = f"{und} {right}", int(payload.get("contracts") or 1)
    else:
        target, contracts = str(payload.get("symbol", "")), None
        und = options.parse(target)["underlying"] if options.is_option(target) else ""
    dsym = options.data_symbol(und)
    quotes, _ = await asyncio.to_thread(marketdata.fetch_quotes, [dsym])
    with db.session() as con:
        exp, plan = _active_or_409(con)
        res = engine.place_option(con, exp, plan, side, target, quotes.get(dsym), "user_order", 1.0,
                                  reason="Your options order", contracts=contracts)
    return {k: v for k, v in res.items() if k != "option_quote"}


@app.get("/api/futures/contracts")
async def api_futures_contracts() -> dict:
    specs = config.rules()["futures"]["contracts"]
    fetched, _ = await asyncio.to_thread(marketdata.fetch_quotes, [v["data"] for v in specs.values()])
    rows = []
    for code, sp in specs.items():
        q = fetched.get(sp["data"]) or {}
        price = q.get("price")
        rows.append({"symbol": "/" + code, "name": sp["name"], "price": price, "multiplier": sp["multiplier"],
                     "tick": sp.get("tick"), "margin": sp["initial_margin"],
                     "notional": round(price * sp["multiplier"], 2) if price else None,
                     "fees_per_side": round(futures.fee_per_side("/" + code), 2),
                     "change_pct": round((price / q["prev_close"] - 1) * 100, 2) if price and q.get("prev_close") else None})
    return {"session_open": futures.session_open(), "contracts": rows, "note": config.rules()["futures"]["note"]}


@app.post("/api/futures/order")
async def api_futures_order(payload: dict = Body(...)) -> dict:
    sym = "/" + str(payload.get("symbol", "")).lstrip("/").upper()
    if not futures.spec(sym):
        raise HTTPException(400, "Unknown futures contract")
    side = str(payload.get("side", "BUY")).upper()
    fetched, _ = await asyncio.to_thread(marketdata.fetch_quotes, [futures.data_symbol(sym)])
    fq = futures.quotes_for([sym], fetched).get(sym)
    with db.session() as con:
        exp, plan = _active_or_409(con)
        res = engine.place_future(con, exp, plan, side, sym, fq, "user_order", 1.0, reason="Your futures order",
                                  contracts=int(payload.get("contracts") or 0) or None)
    return res


@app.get("/api/perps/markets")
async def api_perps_markets() -> dict:
    """The most-traded Hyperliquid perps, for the trade ticket (real prices; trading here is simulated)."""
    try:
        mk = await asyncio.to_thread(perps.markets, True)
    except Exception as exc:
        raise HTTPException(503, f"Hyperliquid's public API didn't answer: {str(exc)[:200]}")
    hl = config.rules()["hyperliquid"]
    rows = [{"symbol": perps.PREFIX + c, "coin": c, "price": m["mid"] or m["mark"],
             "funding_apr_pct": round(m["funding_hourly"] * 24 * 365 * 100, 2) if m["funding_hourly"] is not None else None,
             "day_volume_usd": m["day_volume_usd"], "max_leverage": min(hl["max_leverage"], m["max_leverage"] or 1),
             "change_pct": round((m["mark"] / m["prev_day_px"] - 1) * 100, 2) if m["mark"] and m["prev_day_px"] else None}
            for c, m in mk.items()]
    rows.sort(key=lambda r: -(r["day_volume_usd"] or 0))
    return {"markets": rows[:60], "fee_pct": hl["taker_fee"] * 100, "min_order_usd": hl["min_order_usd"],
            "note": hl["note"]}


@app.post("/api/perps/order")
async def api_perps_order(payload: dict = Body(...)) -> dict:
    sym = perps.symbol_for(str(payload.get("symbol", "")))
    side = str(payload.get("side", "BUY")).upper()
    if side not in ("BUY", "SHORT", "SELL", "COVER"):
        raise HTTPException(400, "Side must be BUY, SHORT, SELL or COVER")
    pq = (await asyncio.to_thread(perps.quotes_for, [sym], True)).get(sym)
    if not pq:
        raise HTTPException(400, f"Hyperliquid doesn't list a {perps.coin(sym)} perp")
    with db.session() as con:
        exp, plan = _active_or_409(con)
        res = engine.place_perp(con, exp, plan, side, sym, pq, "user_order", 1.0, reason="Your Hyperliquid order",
                                amount=float(payload.get("amount") or 0) or None,
                                leverage=float(payload.get("leverage") or 1))
    return res


@app.get("/api/predictions/markets")
async def api_prediction_markets(q: str | None = None) -> dict:
    try:
        rows = await asyncio.to_thread(predictions.markets, q, 40)
    except Exception as exc:
        raise HTTPException(502, f"Couldn't load prediction markets: {exc}")
    return {"markets": rows, "note": config.rules()["predictions"]["note"]}


@app.post("/api/predictions/order")
async def api_prediction_order(payload: dict = Body(...)) -> dict:
    side = "NO" if str(payload.get("side", "YES")).upper() == "NO" else "YES"
    action = "SELL" if str(payload.get("action", "BUY")).upper() == "SELL" else "BUY"
    sym = payload.get("symbol") or predictions.make_symbol(str(payload.get("ticker", "")), side)
    with db.session() as con:
        exp, plan = _active_or_409(con)
        try:
            return await asyncio.to_thread(predictions.order, con, exp, plan, sym, action,
                                           int(payload.get("contracts") or 0) or None)
        except Exception as exc:
            raise HTTPException(400, f"Prediction order failed: {exc}")


@app.get("/api/charts/{cycle_id}/{name}")
def api_chart_image(cycle_id: str, name: str):
    import re
    if not re.fullmatch(r"[0-9a-f]{32}", cycle_id) or not re.fullmatch(r"[A-Za-z0-9_.\-]+\.png", name):
        raise HTTPException(404, "Not found")
    path = config.data_dir() / "charts" / cycle_id / name
    if not path.exists():
        raise HTTPException(404, "Not found")
    return FileResponse(path, media_type="image/png")


@app.get("/api/daily/trades")
def api_daily_trades() -> dict:
    return daily.trades()


@app.get("/api/crypto-report")
def api_crypto_report(date: str | None = None) -> dict:
    return {"report": crypto_report.latest(date), "building": crypto_report.building(),
            "timing": crypto_report.eta(int(config.cfg().get("crypto_report_minutes", 120)))}


@app.post("/api/crypto-report/refresh")
def api_crypto_report_refresh() -> dict:
    if crypto_report.building():
        return {"started": False, "message": "A report is already being built."}
    busy = pipeline.busy()
    threading.Thread(target=crypto_report.refresh, kwargs={"with_ai": not busy, "cycle_running": busy}, daemon=True).start()
    return {"started": True, "message": "Analyzing every coin" + ("" if not busy else
            " (the AI summary waits until the trading cycle finishes)")}


@app.get("/api/buzz")
def api_buzz() -> dict:
    return {"report": buzz.latest(), "building": buzz.building(),
            "every_minutes": int(config.cfg().get("buzz_minutes", 120))}


@app.get("/api/deep")
def api_deep(day: str | None = None) -> dict:
    """The daily deep reads plus today's harvest so far."""
    return {**deep.board(day), "live": harvest.latest_stats()}


@app.post("/api/buzz/refresh")
def api_buzz_refresh() -> dict:
    if buzz.building():
        return {"started": False, "message": "Buzz is already being measured."}
    threading.Thread(target=buzz.refresh, daemon=True).start()
    return {"started": True, "message": "Measuring buzz for every coin (about 2 minutes)"}


@app.get("/api/top-trades")
def api_top_trades() -> dict:
    return top_trades.now()


@app.get("/api/hold-times")
def api_hold_times() -> dict:
    return top_trades.hold_times()


@app.get("/api/daily-wrap")
def api_daily_wrap(date: str | None = None) -> dict:
    return {"wrap": daily_wrap.latest(date), "dates": daily_wrap.dates(), "building": daily_wrap.building(),
            "estimate": daily_wrap.estimate(), "hour_et": int(config.cfg().get("daily_wrap_hour_et", 20))}


@app.post("/api/daily-wrap/refresh")
def api_daily_wrap_refresh() -> dict:
    if daily_wrap.building():
        return {"started": False, "message": "A daily wrap is already being written."}
    threading.Thread(target=daily_wrap.refresh, daemon=True).start()
    return {"started": True, "message": "Reading the last 24 hours of news and prices"}


@app.get("/api/timings")
def api_timings() -> dict:
    """How long each kind of job has taken, and what the next one should take."""
    jobs = ("trading_cycle", "crypto_report_build", "crypto_report_ai", "daily_wrap", "asset_report")
    return {job: {"history": timing.history(job, 20), "estimate": timing.estimate(job)} for job in jobs}


@app.get("/api/memory")
def api_memory(date: str | None = None) -> dict:
    """The day's second brain: notes filed per asset, asset class, market backdrop and decision journal."""
    return {"date": date or market_calendar.market_date().isoformat(), "notes": memory.today(date)}


@app.get("/api/daily/analysis")
def api_daily_analysis(date: str | None = None) -> dict:
    pending = [s for s, _ in daily.pending_reports(limit=50)]
    per = timing.estimate("asset_report", {"model": config.cfg()["models"]["coach"]}, match=("model",))
    return {"date": date or market_calendar.market_date().isoformat(), "reports": daily.reports(date),
            "pending": pending, "pending_estimate_s": round(per["expected_s"] * len(pending), 1), "per_report": per}
