"""Build a portfolio from Robinhood screenshots, read by the Brain's own vision model and checked by code.

1. The vision model (the extractor, qwen3.5) reads each image separately: every holding row it can see (ticker,
   quantity, the dollar figure on the row), and the account total, buying power and cash if shown. Numbers come
   back as text exactly as printed, and anything not visible stays empty; it never guesses.
2. Code merges the images (the same holding on two screenshots counts once) and checks every row:
   - is it on Robinhood's list (coins) or quotable (stocks/ETFs), and which asset class it belongs to,
   - is the figure on the row the price (Robinhood's default), the position's value, or something else, by
     comparing it with a live quote,
   - does everything add up to the total on the screenshot.
3. The builder shows the result with any doubts flagged, and nothing is used until the person confirms.
Images are shrunk to 1024 px on the longest side first: on the Brain a full-size phone screenshot took 3-5 minutes
(or timed out) while 1024 px read all 7 holdings of a real Robinhood screenshot exactly in under a minute.
Uploaded images are processed in memory and never written to disk. The Brain's Desktop/"Shared Images" folder is
kept in sync with the Mac's "Shared Images" folder (scripts/mac); new pictures in it are read once (a small ledger
remembers which were read), and the files themselves are left where they are.
"""
from __future__ import annotations

import base64
import io
import json
import re
import threading
import time
import uuid
from pathlib import Path

from PIL import Image

from datetime import timedelta

from . import (assets, config, crypto, db, engine, experiments, launcher, llm, market_calendar, marketdata, notify,
               pipeline, profiles, timing)

MAX_IMAGES = 8
MAX_IMAGE_BYTES = 12_000_000
MAX_SIDE = 1024
TOTAL_TOLERANCE = 0.02   # holdings must add up to the screenshot's total within 2% (at the screenshot's prices)
FOLDER = Path.home() / "Desktop" / "Shared Images"
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp")
JOBS: dict[str, dict] = {}
_jobs_lock = threading.Lock()
SETTLE_SECONDS = 30      # wait until no new picture has arrived for this long (copying finished) before reading
# The automatic pipeline's latest outcome, shown in the app and to the Mac's send script.
AUTO: dict = {"state": "idle", "message": "", "job_id": None, "at": None, "problems": [], "result": None,
              "profile_id": None, "experiment_id": None, "files": []}


# --- step 1: read each image ---------------------------------------------------------------------------------------
def prepare(data: bytes | str) -> str:
    """Decode (bytes or a base64/data URL), shrink to MAX_SIDE, return base64 JPEG for the vision model."""
    if isinstance(data, str):
        raw = data.split(",", 1)[1] if data.startswith("data:") else data
        try:
            data = base64.b64decode(raw, validate=True)
        except Exception:
            raise ValueError("One of the files isn't a readable image")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("One of the images is too large (over 12 MB)")
    try:
        im = Image.open(io.BytesIO(data))
        im = im.convert("RGB")
    except Exception:
        raise ValueError("One of the files isn't a readable image (use PNG, JPG or WebP)")
    im.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode()


def num(text) -> float | None:
    """'$84,174.97' -> 84174.97, '0.058353 shares' -> 0.058353, '' -> None."""
    if text is None:
        return None
    m = re.search(r"-?\d[\d,]*\.?\d*", str(text).replace(" ", ""))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def read_image(image_b64: str, index: int, total: int) -> dict:
    started = time.time()
    try:
        out = llm.call("image_reader", llm.IMAGE_PORTFOLIO_PROMPT, {"image": index + 1, "of": total},
                       llm.IMAGE_PORTFOLIO_SCHEMA, images=[image_b64])
    finally:
        timing.record("image_read", time.time() - started, _timing_params())
    return llm.ImagePortfolio.model_validate(out).model_dump()


# --- step 2: merge and check -----------------------------------------------------------------------------------------
def merge(reads: list[dict]) -> dict:
    rows: dict[str, dict] = {}
    totals = {"total_value": None, "buying_power": None, "cash": None}
    for r in reads:
        for k in totals:
            v = num(r.get(k))
            if v is not None and totals[k] is None:
                totals[k] = v
        for h in r.get("holdings") or []:
            sym = re.sub(r"[^A-Z0-9.]", "", str(h.get("symbol") or "").upper()).removesuffix("USD") or None
            if not sym:
                continue
            row = rows.setdefault(sym, {"symbol": sym, "section": h.get("section"), "quantity": None,
                                        "shown_value": None, "name": h.get("name") or ""})
            for k in ("quantity", "shown_value"):
                if row[k] is None:
                    row[k] = num(h.get(k))
            if row["section"] in (None, "unknown"):
                row["section"] = h.get("section")
    return {"rows": list(rows.values()), **totals}


def check(merged: dict) -> dict:
    coins = set(crypto.robinhood_coins())
    rows = merged["rows"]
    for r in rows:
        is_coin = r["section"] == "crypto" or (r["section"] != "stocks" and r["symbol"] in coins)
        r["internal"] = f"{r['symbol']}-USD" if is_coin else r["symbol"]
    quotes, _ = marketdata.fetch_quotes([r["internal"] for r in rows]) if rows else ({}, {})
    out_rows, value_now, value_then = [], 0.0, 0.0
    problems: list[str] = []     # anything that must be fixed by a person before a portfolio is built from this
    for r in rows:
        q = quotes.get(r["internal"]) or {}
        live = q.get("price")
        is_coin = r["internal"].endswith("-USD")
        flags = []
        if is_coin and r["symbol"] not in coins:
            flags.append("not on Robinhood's coin list")
            problems.append(f"{r['symbol']} is not on Robinhood's coin list")
        if live is None:
            flags.append("no live price found: check the symbol")
            problems.append(f"no live price for {r['symbol']}: the ticker may be misread")
        qty, shown = r["quantity"], r["shown_value"]
        amount, price_seen = None, None
        if shown is not None and live:
            if abs(shown / live - 1) <= 0.2:
                price_seen = shown                        # Robinhood's default: the row shows the price
            elif qty and abs(shown / (qty * live) - 1) <= 0.2:
                amount = shown                            # the row shows what the position is worth
            else:
                flags.append(f"the ${shown:,.2f} on the row doesn't match the live price (${live:,.4g})")
                problems.append(f"the ${shown:,.2f} on the {r['symbol']} row doesn't match its price or value")
        if qty is None and amount is None:
            flags.append("quantity not readable: enter it by hand")
            problems.append(f"the quantity of {r['symbol']} couldn't be read")
        if price_seen is not None and live and abs(price_seen / live - 1) > 0.05:
            flags.append(f"price on the screenshot (${price_seen:,.4g}) differs from now (${live:,.4g}) by "
                         f"{(price_seen / live - 1) * 100:+.0f}%")
        cls = assets.asset_class(r["internal"], q.get("instrument_type"))
        worth = (qty * live) if (qty and live) else amount
        value_now += worth or 0.0
        # value at the moment of the screenshot (its own prices), so market moves since then don't matter
        value_then += (amount if amount is not None else (qty or 0) * (price_seen or live or 0))
        out_rows.append({"symbol": r["symbol"], "asset": cls if cls in ("stocks", "bonds", "crypto") else "stocks",
                         "name": q.get("name") or r["name"], "qty": qty, "amount": amount if qty is None else None,
                         "avg_cost": price_seen, "live_price": live, "value_now": round(worth, 2) if worth else None,
                         "flags": flags})
    cash = merged["cash"] if merged["cash"] is not None else merged["buying_power"]
    total_now = value_now + (cash or 0.0)
    total_then = value_then + (cash or 0.0)
    shown_total = merged["total_value"]
    total_check = None
    if shown_total:
        # Checked at the screenshot's own prices: a misread quantity shows up; later market moves don't.
        diff = total_then / shown_total - 1
        ok = abs(diff) <= TOTAL_TOLERANCE
        total_check = {"on_screenshot": shown_total, "at_screenshot_prices": round(total_then, 2),
                       "now": round(total_now, 2), "diff_pct": round(diff * 100, 2), "ok": ok,
                       "note": ("Everything adds up to the total on your screenshot" if ok else
                                "The holdings don't add up to the total on your screenshot: a holding may be missing "
                                "(add the screenshot that shows it) or a number was misread")}
        if not ok:
            problems.append(f"the holdings add up to ${total_then:,.2f} but the screenshot shows ${shown_total:,.2f}")
    else:
        problems.append("no account total was visible, so the quantities can't be double-checked: add the "
                        "screenshot that shows your total (the big number at the top of Robinhood's home screen)")
    if not out_rows and cash is None:
        problems.append("no holdings or cash could be read from the pictures")
    return {"holdings": out_rows, "cash": round(cash, 2) if cash is not None else None,
            "cash_source": "cash" if merged["cash"] is not None else "buying power" if merged["buying_power"] is not None
            else None, "total_check": total_check, "problems": problems,
            "note": "Read by the Brain's vision model and checked against live prices. Review before using."}


# --- jobs (reading takes ~30-60 s per image on the Brain) -----------------------------------------------------------
def _timing_params() -> dict:
    return {"model": config.cfg()["models"]["extractor"], "max_side": MAX_SIDE}  # image size drives reading time


def estimate(n: int) -> dict:
    e = timing.estimate("image_read", _timing_params(), match=("model", "max_side"))
    return {"per_image_s": e["expected_s"], "expected_s": round(e["expected_s"] * n, 1), "runs": e["n"]}


def start(images: list[str | bytes], auto: bool = False) -> dict:
    if not images:
        raise ValueError("Add at least one screenshot")
    if len(images) > MAX_IMAGES:
        raise ValueError(f"Up to {MAX_IMAGES} screenshots at a time")
    clean = [prepare(i) for i in images]
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        for k in [k for k, j in JOBS.items() if time.time() - j["started_at"] > 3600]:
            del JOBS[k]                                  # forget old jobs (and their results)
        JOBS[job_id] = {"status": "running", "done": 0, "total": len(clean), "started_at": time.time(),
                        "result": None, "error": None, "estimate": estimate(len(clean)), "auto": auto}
    threading.Thread(target=_run, args=(job_id, clean), daemon=True).start()
    return {"job_id": job_id, "estimate": JOBS[job_id]["estimate"]}


def _seen_path() -> Path:
    return config.data_dir() / "shared_images_seen.json"


def _key(p: Path) -> str:
    return f"{p.name}|{p.stat().st_size}"      # a changed picture with the same name is read again


def _seen() -> set[str]:
    try:
        return set(json.loads(_seen_path().read_text()))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def mark_seen(files) -> None:
    seen = _seen() | {_key(p) for p in files or [] if p.exists()}
    _seen_path().write_text(json.dumps(sorted(seen)))


def folder_files() -> list[Path]:
    """Pictures in the shared folder that haven't been read yet (oldest arrival first, at most MAX_IMAGES)."""
    FOLDER.mkdir(parents=True, exist_ok=True)
    seen = _seen()
    files = [p for p in FOLDER.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_TYPES and _key(p) not in seen]
    return sorted(files, key=lambda p: p.stat().st_ctime)[:MAX_IMAGES]


def start_from_folder(auto: bool = False) -> dict:
    files = folder_files()
    if not files:
        raise ValueError(f"No new pictures in the Brain's '{FOLDER.name}' folder")
    out = start([p.read_bytes() for p in files], auto=auto)
    JOBS[out["job_id"]]["files"] = files
    out["files"] = [p.name for p in files]
    return out


def _run(job_id: str, images: list[str]) -> None:
    job = JOBS[job_id]
    try:
        reads = []
        for i, img in enumerate(images):
            reads.append(read_image(img, i, len(images)))
            job["done"], job["last_done_at"] = i + 1, time.time()
        job["result"] = check(merge(reads))
        job["status"] = "done"
        mark_seen(job.get("files"))                      # read once; the files stay in the shared folder
        if job.get("auto"):
            auto_build(job["result"])
    except Exception as exc:
        job["status"], job["error"] = "error", str(exc)[:300]
        mark_seen(job.get("files"))                      # never retry the same pictures in a loop
        if job.get("auto"):
            _auto(state="error", message=f"Couldn't read the pictures: {str(exc)[:200]}")
    finally:
        images.clear()                                   # drop the pictures as soon as they're read


# --- the automatic pipeline: pictures in the folder -> checked portfolio -> saved (and started) -------------------
def _auto(**kw) -> None:
    AUTO.update(at=config.now_iso(), **kw)
    if kw.get("state") in ("done", "needs_review", "error"):
        with db.session() as con:
            db.event(con, "WARN" if kw["state"] != "done" else "INFO", "SCREENSHOTS", AUTO["message"][:300],
                     {"problems": AUTO.get("problems") or []})
        notify.send("Portfolio from screenshots", AUTO["message"][:900], tags="camera")


def watch_tick() -> None:
    """Called every few seconds by the scheduler: read new pictures once copying has finished."""
    c = config.cfg()
    if not c.get("screenshot_auto", True):
        return
    if any(j["status"] == "running" for j in JOBS.values()):
        return
    files = folder_files()
    # st_ctime = when the file arrived here (a sync keeps the Mac's modification time), so wait until the whole
    # batch has landed before reading it.
    if not files or time.time() - max(p.stat().st_ctime for p in files) < SETTLE_SECONDS:
        return
    out = start_from_folder(auto=True)
    _auto(state="reading", message=f"Reading {len(out['files'])} picture(s) from the Brain's folder",
          job_id=out["job_id"], files=out["files"], problems=[], result=None, profile_id=None, experiment_id=None)


def auto_build(result: dict) -> dict:
    """Turn a checked reading into a saved portfolio, and start it when nothing else is running. Anything the checks
    couldn't confirm stops here for a person to review: the pipeline never guesses."""
    c = config.cfg()
    if result["problems"]:
        _auto(state="needs_review", result=result, problems=result["problems"],
              message="Screenshots read, but they need your review before a portfolio is built: "
                      + "; ".join(result["problems"][:3]))
        return AUTO
    pct, days = float(c.get("screenshot_goal_pct", 10)), int(c.get("screenshot_goal_days", 10))
    now_local = config.now_utc().astimezone(config.ET)
    payload = {"name": f"From screenshots {now_local.strftime('%b %-d, %-I:%M %p')}", "cash": result["cash"] or 0.0,
               "account_mode": c.get("screenshot_account_mode", "limited_margin"), "plan": "auto", "focus": "crypto",
               "target_date": (market_calendar.market_date() + timedelta(days=days)).isoformat(),
               "holdings": [{"symbol": h["symbol"], "asset": h["asset"], "qty": h["qty"], "amount": h["amount"],
                             "avg_cost": h["avg_cost"]} for h in result["holdings"]]}
    try:
        quotes = launcher.quotes_for(payload)
        equity = experiments.preview(payload, quotes)["starting_equity"]
        payload["target_value"] = round(equity * (1 + pct / 100), 2)
        with db.session() as con:
            pid = profiles.save(con, payload)
            running = engine.active_experiment(con) is not None
    except ValueError as exc:
        _auto(state="needs_review", result=result, problems=[str(exc)],
              message=f"Screenshots read, but the portfolio couldn't be built: {exc}")
        return AUTO
    summary = (f"Saved '{payload['name']}': {len(payload['holdings'])} holding(s) and ${payload['cash']:,.2f} cash, "
               f"worth ${equity:,.2f}; goal ${payload['target_value']:,.2f} (+{pct:g}%) by {payload['target_date']}.")
    exp_id, started = None, False
    if c.get("screenshot_autostart", True) and not running:
        try:
            with db.session() as con:
                run = profiles.run_payload(con, pid)  # exactly what pressing Start on the saved portfolio runs
            exp_id = launcher.launch(run, quotes, True, True, pid)["experiment_id"]
            started = True
        except (launcher.Busy, ValueError) as exc:
            summary += f" Not started ({exc}); start it from Portfolios."
    elif running:
        summary += " Another portfolio is running, so it was only saved: open Portfolios to switch to it."
    else:
        summary += " Starting automatically is turned off: open Portfolios to start it."
    _auto(state="done", result=result, problems=[], profile_id=pid, experiment_id=exp_id,
          message=summary + (" It's running now; the first analysis has started." if started else ""))
    return AUTO


def auto_status() -> dict:
    out = {k: v for k, v in AUTO.items()}
    job = JOBS.get(AUTO.get("job_id") or "")
    if AUTO["state"] == "reading" and job:
        out["progress"] = status(AUTO["job_id"])
        out["progress"].pop("result", None)
    return out


def status(job_id: str) -> dict:
    job = JOBS.get(job_id)
    if not job:
        raise KeyError(job_id)
    elapsed = time.time() - job["started_at"]
    left = 0.0
    if job["status"] == "running":   # the picture being read now counts down; the rest take the usual time each
        per = job["estimate"]["per_image_s"]
        on_this = time.time() - job.get("last_done_at", job["started_at"])
        left = round(max(5.0, per - on_this) + per * (job["total"] - job["done"] - 1), 1)
    return {"status": job["status"], "done": job["done"], "total": job["total"], "elapsed_s": round(elapsed, 1),
            "remaining_s": left, "waiting_for_models": job["status"] == "running" and pipeline.busy(),
            "result": job["result"], "error": job["error"]}
