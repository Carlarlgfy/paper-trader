"""Daily deep read: once a day's harvest is boiled down (trader/harvest.py), the strongest local model reads EVERY coin's
whole day and thinks it through: up to 120 Bluesky posts, 60 Reddit posts and comments and 40 headlines, next to that
day's order flow (who was buying, whale trades), liquidity, futures positioning and the current technicals and
measured odds. It takes its time (minutes per coin, between trading cycles); the read is meant to be thorough.

The answer has the same call as the intraday Buzz read (consider_buy / watch / avoid_chasing / avoid) and code holds
it to the same rules (buzz.apply_rules): hype or a move that already happened never earns a buy by itself.
The trading cycle shows each shortlisted coin's latest deep read to the strategist and the critic.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import timedelta

from . import buzz, config, db, llm, memory, timing

MAX_AGE_HOURS = 48      # the trading cycle uses the latest day's read while it is this fresh
_lock = threading.Lock()


def latest_day() -> str | None:
    with db.session() as con:
        r = con.execute("SELECT day FROM daily_harvest ORDER BY day DESC LIMIT 1").fetchone()
    return r["day"] if r else None


def pending(day: str) -> list[str]:
    """Coins of that day not yet read: holdings first, then by trading volume (every coin gets read)."""
    with db.session() as con:
        rows = con.execute("SELECT symbol, data_json FROM daily_coin_data WHERE day=?", (day,)).fetchall()
        done = {r["symbol"] for r in con.execute("SELECT symbol FROM daily_deep_reads WHERE day=?", (day,))}
    try:
        held = set(buzz._held_coins())
    except Exception:
        held = set()
    vol = {r["symbol"]: (json.loads(r["data_json"]).get("market") or {}).get("volume_usd") or 0 for r in rows}
    return [s for s in sorted(vol, key=lambda s: (s not in held, -vol[s])) if s not in done]


def read_coin(day: str, symbol: str, tech: dict | None) -> dict:
    with db.session() as con:
        r = con.execute("SELECT data_json FROM daily_coin_data WHERE day=? AND symbol=?", (day, symbol)).fetchone()
    data = json.loads(r["data_json"])
    texts = data.pop("texts", {}) or {}
    tech = tech or {"price": {}}
    flag = buzz.already_ran(tech.get("price") or {})
    payload = {
        "coin": symbol, "day_utc": day, "that_day": data,
        **{k: v for k, v in tech.items() if k != "measured_at"},
        "code_flags": {"already_ran": flag},
        # most important first: llm.fit trims from the end of each list if the model's window runs out
        "headlines": [f"N{i + 1}. [{x['s']}] {x['x']}" for i, x in enumerate(texts.get("news", []))],
        "reddit": [f"R{i + 1}. ({'comment' if x['k'] == 'comments' else 'post'}) {x['x']}"
                   for i, x in enumerate(texts.get("reddit", []))],
        "bluesky": [f"B{i + 1}. {x['x']}" for i, x in enumerate(texts.get("bluesky", []))]}
    started = time.time()
    model = config.cfg()["models"][llm.STAGE_MODEL["deep_reader"]]
    try:
        out = llm.DeepRead.model_validate(llm.call("deep_reader", llm.DEEP_READ_PROMPT, payload,
                                                   llm.DEEP_READ_SCHEMA)).model_dump()
    except Exception:
        timing.record("deep_read", time.time() - started, {"model": model}, ok=False)
        raise
    timing.record("deep_read", time.time() - started, {"model": model})
    out = buzz.apply_rules(out, tech, flag)
    out.update(read_at=config.now_iso(), model=model, seconds=round(time.time() - started, 1),
               items_read={k: len(payload[k]) for k in ("headlines", "reddit", "bluesky")}, trimmed=llm.usage()["trimmed"])
    return out


def read_pending(max_coins: int = 1, busy=lambda: False) -> int:
    """Read the next coin(s) of the latest processed day while the models are free."""
    day = latest_day()
    if not day or not _lock.acquire(blocking=False):
        return 0
    try:
        todo = pending(day)
        if not todo:
            return 0
        tech = buzz.technicals()
        done = 0
        for sym in todo[:max_coins]:
            if busy():
                break
            try:
                r = read_coin(day, sym, tech.get(sym))
            except Exception as exc:
                r = {"error": str(exc)[:200], "read_at": config.now_iso()}
            with db.session() as con:
                con.execute("INSERT OR REPLACE INTO daily_deep_reads(day, symbol, read_at, read_json) VALUES(?,?,?,?)",
                            (day, sym, r["read_at"], json.dumps(r)))
                if "error" not in r:
                    memory.write(con, "asset", sym, "deep_read",
                                 f"Deep read of {day}: {r['call']} ({r['stage']}); flow: {r['order_flow'][:100]}; "
                                 f"{r['reasoning'][:110]}")
            done += 1
        return done
    finally:
        _lock.release()


def reads_for(symbols: list[str] | None = None) -> dict[str, dict]:
    """Each coin's latest deep read (compact) for the trading cycle."""
    since = (config.now_utc() - timedelta(hours=MAX_AGE_HOURS)).isoformat()
    with db.session() as con:
        rows = con.execute("SELECT day, symbol, read_json FROM daily_deep_reads WHERE read_at>=? ORDER BY day DESC",
                           (since,)).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        s = row["symbol"]
        if s in out or (symbols and s not in symbols):
            continue
        r = json.loads(row["read_json"])
        if "error" in r:
            continue
        out[s] = {"day": row["day"], **{k: r[k] for k in ("call", "stage", "already_priced_in", "technicals_agree",
                                                          "sentiment", "confidence")},
                  "order_flow": r["order_flow"][:220], "catalyst": r["catalyst"][:160], "red_flags": r["red_flags"][:120],
                  "outlook": r["outlook"][:220], "reasoning": r["reasoning"][:320]}
    return out


def board(day: str | None = None) -> dict:
    """Every coin's deep read for a day (the Buzz tab)."""
    day = day or latest_day()
    if not day:
        return {"day": None, "reads": [], "pending": 0}
    with db.session() as con:
        rows = con.execute("SELECT symbol, read_json FROM daily_deep_reads WHERE day=?", (day,)).fetchall()
        n = con.execute("SELECT COUNT(*) FROM daily_coin_data WHERE day=?", (day,)).fetchone()[0]
        h = con.execute("SELECT stats_json FROM daily_harvest WHERE day=?", (day,)).fetchone()
    reads = [{"symbol": r["symbol"], **json.loads(r["read_json"])} for r in rows]
    order = {"consider_buy": 0, "watch": 1, "avoid_chasing": 2, "avoid": 3}
    reads.sort(key=lambda r: (order.get(r.get("call"), 4), -(r.get("confidence") or 0)))
    return {"day": day, "reads": reads, "coins": n, "pending": n - len(reads),
            "harvest": json.loads(h["stats_json"]) if h else None}
