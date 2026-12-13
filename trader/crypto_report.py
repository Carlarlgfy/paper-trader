"""Crypto Report: every Robinhood coin analyzed by code, plus a short AI write-up of the day.

For each coin (stablecoins skipped):
  - technicals (ta.py) on 15-minute bars plus the daily trend,
  - measured odds and expected value (setups.py) from a year of daily bars,
  - how tightly it moves with Bitcoin (correlation and beta over 30 days), and its strength versus Bitcoin,
  - the best long and the best short that were possible in the last 24 hours (hindsight), after Robinhood's
    spread, with what could actually be done on Robinhood (coins can't be shorted; BTC/ETH via micro futures),
  - a code-made recommendation (BUY / SHORT via futures / SELL-AVOID / WATCH) that follows the same rules as the bot.

Everything above is plain math (about a minute, mostly downloads). One small-model call then writes the
narrative from a compressed summary, never from the raw data.
"""
from __future__ import annotations

import json
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from . import config, context, crypto, db, horizons, llm, market_calendar, memory, setups, ta, timing

_building = threading.Lock()
_progress_lock = threading.Lock()
EXAMPLE_DOLLARS = 1000.0
# Live progress of the build in progress (read by the API for the progress bar and time left).
PROGRESS: dict = {"phase": None, "done": 0, "total": 0, "started_at": None, "params": {}, "expected_s": None}


# --- building blocks -----------------------------------------------------------------------------------------------
def hindsight(bars: list[dict], now: datetime, hours: int = 24, cost: float = 0.0) -> dict | None:
    """Best buy-low-sell-later and best short-high-cover-later inside the window (perfect hindsight)."""
    since = now - timedelta(hours=hours)
    w = [b for b in bars if b.get("c") is not None and datetime.fromisoformat(b["t"]) >= since]
    if len(w) < 8:
        return None
    lo_i = hi_i = 0
    best_long = best_short = (0.0, 0, 0)
    for j, b in enumerate(w):
        lo, hi = float(b["l"] or b["c"]), float(b["h"] or b["c"])
        if lo > 0 and float(w[lo_i]["l"] or w[lo_i]["c"]) > 0:
            gain = hi / float(w[lo_i]["l"] or w[lo_i]["c"]) - 1
            if gain > best_long[0]:
                best_long = (gain, lo_i, j)
        drop = 1 - lo / float(w[hi_i]["h"] or w[hi_i]["c"])
        if drop > best_short[0]:
            best_short = (drop, hi_i, j)
        if lo < float(w[lo_i]["l"] or w[lo_i]["c"]):
            lo_i = j
        if hi > float(w[hi_i]["h"] or w[hi_i]["c"]):
            hi_i = j

    def pack(g, i, j, entry_key, exit_key):
        return {"gross_pct": round(g * 100, 2), "net_pct": round((g - 2 * cost) * 100, 2),
                "entry": float(w[i][entry_key] or w[i]["c"]), "exit": float(w[j][exit_key] or w[j]["c"]),
                "from": w[i]["t"], "to": w[j]["t"]}
    first, last = float(w[0]["o"] or w[0]["c"]), float(w[-1]["c"])
    return {"long": pack(*best_long, "l", "h"), "short": pack(*best_short, "h", "l"),
            "hold_pct": round((last / first - 1) * 100, 2), "range_pct": round(
                (max(float(b["h"] or b["c"]) for b in w) / min(float(b["l"] or b["c"]) for b in w) - 1) * 100, 2)}


def btc_link(daily: list[dict], btc_daily: list[dict], days: int = 30) -> dict | None:
    """Correlation and beta of daily returns to Bitcoin: how much of this coin's move is just Bitcoin's move."""
    by_day = {b["t"][:10]: float(b["c"]) for b in btc_daily if b.get("c")}
    pairs = [(float(b["c"]), by_day[b["t"][:10]]) for b in daily[-(days + 1):] if b.get("c") and b["t"][:10] in by_day]
    if len(pairs) < 15:
        return None
    x = [pairs[i][1] / pairs[i - 1][1] - 1 for i in range(1, len(pairs))]
    y = [pairs[i][0] / pairs[i - 1][0] - 1 for i in range(1, len(pairs))]
    mx, my = sum(x) / len(x), sum(y) / len(y)
    cov = sum((a - mx) * (b - my) for a, b in zip(x, y))
    vx, vy = sum((a - mx) ** 2 for a in x), sum((b - my) ** 2 for b in y)
    if vx <= 0 or vy <= 0:
        return None
    return {"corr": round(cov / math.sqrt(vx * vy), 2), "beta": round(cov / vx, 2)}


def recommend(c: dict) -> dict:
    """Same logic as the bot: a trade must beat cash after costs, with enough history, and the technicals must not
    fight it. Shorting a coin is only possible on Robinhood through the BTC/ETH micro futures."""
    st, t = c.get("setup") or {}, c.get("technicals") or {}
    comp = (t.get("composite_score") or 0) / 100   # ta.py scores -100..100; its labels: +-20 buy/sell, +-50 strong
    lg, sh = st.get("long") or {}, st.get("short") or {}
    rs = c.get("vs_btc_24h_pct") or 0.0
    why = []
    if lg.get("beats_cash") and (lg.get("kelly_pct") or 0) > 0 and not lg.get("low_confidence") and comp >= 0:
        strong = comp >= 0.3 and rs > 0
        move = (f" to hit +{lg['reward_pct']}% before -{lg['risk_pct']}%" if lg.get("reward_pct") is not None else "")
        why.append(f"long odds {lg['p_target']:.0%}{move}, EV {lg['move_ev_pct']:+.2f}% over {st.get('horizon_days', 5)} days")
        why.append(f"technicals {t.get('label')} ({comp * 100:+.0f})" + (", stronger than Bitcoin today" if rs > 0 else ""))
        return {"action": "BUY", "strength": "strong" if strong else "moderate", "why": why}
    if c["symbol"] in setups.FUTURE_PROXY and sh.get("beats_cash") and (sh.get("kelly_pct") or 0) > 0 \
            and not sh.get("low_confidence") and comp <= 0:
        why.append(f"short odds {sh['p_target']:.0%}, EV {sh['move_ev_pct']:+.2f}%; tradable as a "
                   f"{setups.FUTURE_PROXY[c['symbol']]} micro future (margin account with futures)")
        return {"action": "SHORT", "strength": "moderate", "why": why}
    if comp <= -0.2 and (lg.get("move_ev_pct") is None or lg["move_ev_pct"] < 0):
        why.append(f"technicals {t.get('label')} ({comp * 100:+.0f}) and the long setup doesn't pay")
        return {"action": "SELL", "strength": "avoid", "why": why}
    if lg:
        why.append("long setup doesn't beat cash yet" if not lg.get("beats_cash") else
                   "too few past examples to trust the odds" if lg.get("low_confidence") else "technicals disagree")
    else:
        why.append("not enough price history to measure odds")
    return {"action": "WATCH", "strength": "", "why": why}


def _futures_pnl(symbol: str, move_points: float) -> dict | None:
    fut = setups.FUTURE_PROXY.get(symbol)
    if not fut:
        return None
    book = config.rules()["futures"]
    spec = book["contracts"][fut.lstrip("/")]
    fees = 2 * (book["commission_per_side"] + spec["exchange_fee"])
    return {"contract": fut, "dollars_per_contract": round(move_points * spec["multiplier"] - fees, 2),
            "margin_per_contract": spec["initial_margin"]}


# --- the report ----------------------------------------------------------------------------------------------------
def _analyze(base: str, row: dict, btc_daily: list[dict], now: datetime, cost: float) -> dict:
    sym = f"{base}-USD"
    out = {"symbol": sym, "name": row.get("name") or base, "price": row.get("current_price"),
           "change_1h_pct": row.get("price_change_percentage_1h_in_currency"),
           "change_24h_pct": row.get("price_change_percentage_24h_in_currency"),
           "change_7d_pct": row.get("price_change_percentage_7d_in_currency"),
           "volume_24h": row.get("total_volume"), "market_cap": row.get("market_cap")}
    try:
        q = crypto.quote(sym)
    except Exception as exc:
        return {**out, "error": str(exc)[:120]}
    try:
        daily = setups.daily_bars(sym)
    except Exception:
        daily = []
    tech = ta.analyze(q.get("bars") or [], daily)
    out["technicals"] = ta.brief(tech)
    out["setup"] = setups.brief(setups.setup(sym, q, daily, {}, True, False)) if daily else None
    out["ladder"] = horizons.ladder(daily, q.get("price"), cost) if daily else None
    out["ladder_short"] = horizons.ladder(daily, q.get("price"), cost, -1) if daily else None
    out["hindsight"] = hindsight(q.get("bars") or [], now, 24, cost)
    out["btc_link"] = btc_link(daily, btc_daily) if base != "BTC" else {"corr": 1.0, "beta": 1.0}
    return out


def _build_params(n_coins: int, with_ai: bool, cycle_running: bool) -> dict:
    today = market_calendar.market_date().isoformat()
    with db.session() as con:
        first = not con.execute("SELECT 1 FROM crypto_reports WHERE market_date=?", (today,)).fetchone()
    return {"coins": n_coins, "first_of_day": first, "with_ai": with_ai, "cycle_running": cycle_running}


def estimate(params: dict) -> dict:
    """Expected time for a full report under these conditions: the code build plus the AI write-up."""
    b = timing.estimate("crypto_report_build", params, match=("first_of_day", "cycle_running"), per="coins")
    a = timing.estimate("crypto_report_ai", {"model": config.cfg()["models"]["coach"]}, match=("model",)) \
        if params.get("with_ai") else None
    total = b["expected_s"] + (a["expected_s"] if a else 0)
    return {"build": b, "ai": a, "expected_s": round(total, 1),
            "low_s": round(b["low_s"] + (a["low_s"] if a else 0), 1), "high_s": round(b["high_s"] + (a["high_s"] if a else 0), 1)}


def build(with_ai: bool = False, cycle_running: bool = False) -> dict:
    """Analyze every Robinhood coin (code only) and store the report. The AI narrative is added by narrate()."""
    started = time.time()
    now = config.now_utc()
    coins = crypto.market()
    skip = set(config.rules()["crypto"]["stablecoins_excluded_from_scan"])
    cost = config.rules()["fill_model_bps"]["CRYPTOCURRENCY"] / 10_000
    try:
        btc_daily = setups.daily_bars("BTC-USD")
    except Exception:
        btc_daily = []
    bases = [b for b in coins if b not in skip]
    params = _build_params(len(bases), with_ai, cycle_running)
    PROGRESS.update(phase="analyzing coins", done=0, total=len(bases), started_at=started, params=params,
                    expected_s=estimate(params)["expected_s"])

    def one(b):
        try:
            return _analyze(b, coins[b], btc_daily, now, cost)
        finally:
            with _progress_lock:
                PROGRESS["done"] += 1
    with ThreadPoolExecutor(max_workers=4) as pool:  # Coinbase's public API allows ~10 requests a second
        rows = list(pool.map(one, bases))
    btc24 = (coins.get("BTC") or {}).get("price_change_percentage_24h_in_currency") or 0.0
    for r in rows:
        if r.get("change_24h_pct") is not None:
            r["vs_btc_24h_pct"] = round(r["change_24h_pct"] - btc24, 2)
        r["recommendation"] = recommend(r) if not r.get("error") else {"action": "WATCH", "strength": "",
                                                                         "why": ["no data: " + r["error"]]}
        for side in ("long", "short"):
            h = (r.get("hindsight") or {}).get(side)
            if h:
                h["dollars_on_example"] = round(EXAMPLE_DOLLARS * h["net_pct"] / 100, 2)
                fut = _futures_pnl(r["symbol"], h["exit"] - h["entry"] if side == "long" else h["entry"] - h["exit"])
                fut_text = (f"{'buy' if side == 'long' else 'short'} 1 {fut['contract']} micro future: "
                            f"${fut['dollars_per_contract']:,.2f} after fees (margin ${fut['margin_per_contract']:,})"
                            if fut else None)
                if side == "long":
                    h["robinhood_way"] = "buy the coin" + (f", or {fut_text}" if fut_text else "")
                else:
                    h["robinhood_way"] = fut_text  # None: Robinhood can't short spot crypto
    report = {"created_at": config.now_iso(), "market_date": market_calendar.market_date().isoformat(),
              "example_dollars": EXAMPLE_DOLLARS, "round_trip_cost_pct": round(2 * cost * 100, 2),
              "overview": _overview(rows, coins), "coins": rows}
    report["leaders"] = _leaders(rows)
    with db.session() as con:
        cur = con.execute("INSERT INTO crypto_reports(market_date, created_at, report_json) VALUES(?,?,?)",
                          (report["market_date"], report["created_at"], json.dumps(report, default=str)))
        report["id"] = cur.lastrowid
        o = report["overview"]
        memory.write(con, "class", "crypto", "crypto_report",
                     f"full report: {o['up']}/{o['coins']} coins up 24h, median {o['median_24h_pct']:+.1f}%, "
                     f"{o['daily_uptrend_share']:.0%} in daily uptrends, avg corr to BTC {o['avg_btc_corr']}; "
                     f"BUY setups: {', '.join(x['symbol'] for x in report['leaders']['buy_setups'][:4]) or 'none'}")
    report["build_seconds"] = round(time.time() - started, 1)
    timing.record("crypto_report_build", report["build_seconds"], params)
    return report


def _overview(rows: list[dict], coins: dict) -> dict:
    ok = [r for r in rows if r.get("change_24h_pct") is not None]
    ch = sorted(r["change_24h_pct"] for r in ok)
    trends = [((r.get("technicals") or {}).get("trends") or {}).get("daily") for r in rows]
    corrs = [r["btc_link"]["corr"] for r in rows if r.get("btc_link") and r["symbol"] != "BTC-USD"]
    btc = coins.get("BTC") or {}
    total_cap = sum((r.get("market_cap") or 0) for r in ok)
    fg = None
    try:
        fg = context.fear_greed()
    except Exception:
        pass
    return {"coins": len(rows), "up": sum(1 for x in ch if x > 0), "down": sum(1 for x in ch if x < 0),
            "median_24h_pct": round(ch[len(ch) // 2], 2) if ch else 0.0,
            "daily_uptrend_share": round(sum(1 for t in trends if t == "up") / max(1, sum(1 for t in trends if t)), 2),
            "avg_btc_corr": round(sum(corrs) / len(corrs), 2) if corrs else None,
            "btc_following": _follow_label(sum(corrs) / len(corrs)) if corrs else None,
            "btc_24h_pct": btc.get("price_change_percentage_24h_in_currency"),
            "btc_share_of_robinhood_cap": round((btc.get("market_cap") or 0) / total_cap, 2) if total_cap else None,
            "recommendations": {a: sum(1 for r in rows if r["recommendation"]["action"] == a)
                                for a in ("BUY", "SHORT", "SELL", "WATCH")},
            "fear_greed": fg}


def _follow_label(corr: float) -> str:
    """Words for the average correlation, so a small model doesn't have to judge what 0.58 means."""
    return ("very high: almost everything moves with Bitcoin" if corr >= 0.8 else
            "high: most coins follow Bitcoin" if corr >= 0.65 else
            "moderate: Bitcoin matters, but coins also move on their own" if corr >= 0.45 else
            "low: coins are moving on their own stories")


def _leaders(rows: list[dict], n: int = 8) -> dict:
    ok = [r for r in rows if r.get("change_24h_pct") is not None]

    def slim(r, extra=None):
        return {"symbol": r["symbol"], "name": r["name"], "price": r["price"], "change_24h_pct": r["change_24h_pct"],
                "change_7d_pct": r.get("change_7d_pct"), **(extra or {})}
    hl = [r for r in rows if (r.get("hindsight") or {}).get("long")]
    hs = [r for r in rows if (r.get("hindsight") or {}).get("short")]
    buys = sorted((r for r in rows if r["recommendation"]["action"] == "BUY"),
                  key=lambda r: -((r.get("setup") or {}).get("long") or {}).get("move_ev_pct", 0))
    return {
        "gainers_24h": [slim(r) for r in sorted(ok, key=lambda r: -r["change_24h_pct"])[:n]],
        "losers_24h": [slim(r) for r in sorted(ok, key=lambda r: r["change_24h_pct"])[:n]],
        "gainers_7d": [slim(r) for r in sorted((r for r in ok if r.get("change_7d_pct") is not None),
                                               key=lambda r: -r["change_7d_pct"])[:n]],
        "best_longs": [slim(r, {"move": r["hindsight"]["long"]})
                       for r in sorted(hl, key=lambda r: -r["hindsight"]["long"]["net_pct"])[:n]],
        "best_shorts": [slim(r, {"move": r["hindsight"]["short"]})
                        for r in sorted(hs, key=lambda r: -r["hindsight"]["short"]["net_pct"])[:n]],
        "tradable_shorts": [slim(r, {"move": r["hindsight"]["short"]}) for r in hs if r["hindsight"]["short"].get("robinhood_way")],
        "buy_setups": [slim(r, {"ev_pct": r["setup"]["long"]["move_ev_pct"], "p_target": r["setup"]["long"]["p_target"],
                                "p_stop": r["setup"]["long"]["p_stop"],
                                "strength": r["recommendation"]["strength"]}) for r in buys[:n]],
    }


def narrate(report: dict) -> dict:
    """One small-model call turns the compressed numbers into a readable daily write-up."""
    lead = report["leaders"]

    def et(ts):
        return datetime.fromisoformat(ts).astimezone(config.ET).strftime("%-I:%M %p ET")

    def mv(x):
        m = x["move"]
        return {"symbol": x["symbol"], "net_pct": m["net_pct"], "from": et(m["from"]), "to": et(m["to"]),
                "robinhood_way": m.get("robinhood_way") or "not possible on Robinhood (coins can't be shorted)"}
    data = {"overview": report["overview"], "round_trip_cost_pct": report["round_trip_cost_pct"],
            "top_gainers_24h": [(x["symbol"], x["change_24h_pct"]) for x in lead["gainers_24h"][:5]],
            "top_losers_24h": [(x["symbol"], x["change_24h_pct"]) for x in lead["losers_24h"][:5]],
            "top_gainers_7d": [(x["symbol"], x["change_7d_pct"]) for x in lead["gainers_7d"][:5]],
            "best_hindsight_longs": [mv(x) for x in lead["best_longs"][:5]],
            "best_hindsight_shorts": [mv(x) for x in lead["best_shorts"][:5]],
            "tradable_shorts": [mv(x) for x in lead["tradable_shorts"][:2]],
            "buy_setups_now": [{k: x[k] for k in ("symbol", "ev_pct", "p_target", "strength")} for x in lead["buy_setups"][:5]],
            "earlier_today": memory.recall([], budget_chars=800).get("crypto", [])}
    started = time.time()
    PROGRESS.update(phase="AI writing the summary", ai_started_at=started)
    try:
        out = llm.CryptoReport.model_validate(llm.call("crypto_reporter", llm.CRYPTO_REPORT_PROMPT, data,
                                                       llm.CRYPTO_REPORT_SCHEMA)).model_dump()
    except Exception:
        timing.record("crypto_report_ai", time.time() - started, {"model": config.cfg()["models"]["coach"]}, ok=False)
        raise
    report["ai_seconds"] = round(time.time() - started, 1)
    timing.record("crypto_report_ai", report["ai_seconds"], {"model": config.cfg()["models"]["coach"]})
    report["ai"] = {**out, "written_at": config.now_iso()}
    with db.session() as con:
        con.execute("UPDATE crypto_reports SET report_json=? WHERE id=?", (json.dumps(report, default=str), report["id"]))
        memory.write(con, "class", "crypto", "crypto_report_ai", f"{out['verdict']}: {out['headline']}")
    return report


def refresh(with_ai: bool = True, cycle_running: bool = False) -> dict | None:
    """Build (and narrate) a fresh report unless one is already being built."""
    if not _building.acquire(blocking=False):
        return None
    try:
        report = build(with_ai, cycle_running)
        if with_ai:
            try:
                report = narrate(report)
            except Exception as exc:
                report["ai_error"] = str(exc)[:300]
        return report
    finally:
        PROGRESS.update(phase=None)
        _building.release()


def narrate_pending() -> dict | None:
    """Write the AI summary for the latest report if it was built while the models were busy."""
    last = latest()
    if not last or "ai" in last or not _building.acquire(blocking=False):
        return None
    try:
        PROGRESS.update(started_at=time.time(), done=0, total=0,
                        params={"coins": len(last["coins"]), "first_of_day": False, "with_ai": True, "cycle_running": False})
        return narrate(last)
    finally:
        PROGRESS.update(phase=None)
        _building.release()


def building() -> bool:
    return _building.locked()


def eta(every_minutes: int) -> dict:
    """What the screen shows: progress and time left while building, otherwise when the next report comes and how
    long it will take."""
    if building() and PROGRESS.get("started_at"):
        p = dict(PROGRESS)
        elapsed = time.time() - p["started_at"]
        est = estimate(p["params"])
        if p["phase"] == "analyzing coins":
            build_left = timing.remaining(est["build"]["expected_s"], elapsed, p["done"], p["total"])
            left = build_left + (est["ai"]["expected_s"] if est["ai"] else 0)
        else:  # AI phase: time left of the write-up, after whatever the build took
            ai = est["ai"] or timing.estimate("crypto_report_ai", {"model": config.cfg()["models"]["coach"]}, match=("model",))
            ai_started = p.get("ai_started_at") or p["started_at"]
            left = timing.remaining(ai["expected_s"], time.time() - ai_started)
        return {"building": True, "phase": p["phase"], "done": p["done"], "total": p["total"],
                "elapsed_s": round(elapsed, 1), "remaining_s": round(left, 1), "estimate": est}
    last = latest()
    nxt = (datetime.fromisoformat(last["created_at"]) + timedelta(minutes=every_minutes)).isoformat() if last else None
    n = len(last["coins"]) if last else len(crypto.robinhood_coins())
    params = {"coins": n, "first_of_day": not last or last.get("market_date") != market_calendar.market_date().isoformat(),
              "with_ai": True, "cycle_running": False}
    return {"building": False, "next_at": nxt, "estimate": estimate(params),
            "last": {"build_s": last.get("build_seconds"), "ai_s": last.get("ai_seconds")} if last else None}


def latest(date: str | None = None) -> dict | None:
    with db.session() as con:
        if date:
            r = db.row(con, "SELECT id, report_json FROM crypto_reports WHERE market_date=? ORDER BY id DESC LIMIT 1", (date,))
        else:
            r = db.row(con, "SELECT id, report_json FROM crypto_reports ORDER BY id DESC LIMIT 1")
    return {**json.loads(r["report_json"]), "id": r["id"]} if r else None


def due(every_minutes: int) -> bool:
    last = latest()
    if not last:
        return True
    return (config.now_utc() - datetime.fromisoformat(last["created_at"])).total_seconds() >= every_minutes * 60


def recommendations(max_age_hours: float = 3.0) -> dict[str, dict]:
    """symbol -> {action, ev_pct} from a recent report, so the bot's scan can favor coins with real setups."""
    try:
        r = latest()
    except Exception:
        return {}
    if not r or (config.now_utc() - datetime.fromisoformat(r["created_at"])).total_seconds() > max_age_hours * 3600:
        return {}
    return {c["symbol"]: {"action": c["recommendation"]["action"],
                          "ev_pct": ((c.get("setup") or {}).get("long") or {}).get("move_ev_pct")}
            for c in r["coins"] if c.get("recommendation")}
