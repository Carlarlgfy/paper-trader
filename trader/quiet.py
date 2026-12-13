"""Quiet coins: look for coins that have NOT pumped yet, instead of chasing the ones that already did.

Every Robinhood coin (stablecoins aside) is checked in code each cycle, from about a year of daily bars:
  - not pumped:   20-day change between -15% and +15%, 60-day change at most +30%,
  - coiled:       today's daily range (ATR %) is in the calmest 30% of its last 120 days (volatility squeeze),
  - waking up:    the last 7 days' dollar volume is at least 1.2x the 60-day average,
  - balanced:     daily RSI between 40 and 60 (neither overbought nor collapsing).
A coin meeting all four is "quiet". Quiet coins are ranked by how coiled and how much volume is returning.

The odds are POOLED: one coin rarely has more than a handful of quiet days, so instead of asking "what did BAT do
after its own quiet days" (a few samples), we ask "what did every Robinhood coin do after a quiet day" (hundreds).
Outcomes use the same holding geometry as horizons.ladder (target 1.5x the stop, stop capped at max_stop_pct),
so the numbers are directly comparable with the rest of the bot.

The anti-chase guard (`chase`) flags coins that already ran: up 50%+ in 20 days or daily RSI 75+. Plans that use
it block new buys of those coins.
"""
from __future__ import annotations

import math
import threading
from concurrent.futures import ThreadPoolExecutor

from . import config, market_calendar, setups

HOLD_DAYS = 10
_pool_cache: dict = {}
_lock = threading.Lock()


def params() -> dict:
    return config.rules()["quiet_coins"]


def series(bars: list[dict]) -> dict:
    """Arrays the features need, aligned with `bars`."""
    c = [float(b["c"]) for b in bars]
    h = [float(b["h"] or b["c"]) for b in bars]
    lo = [float(b["l"] or b["c"]) for b in bars]
    dv = [float(b.get("v") or 0) * float(b["c"]) for b in bars]
    _, _, _, atr = setups._series(bars)
    rsi = [None] * len(c)
    gain = loss = 0.0
    for i in range(1, len(c)):
        ch = c[i] - c[i - 1]
        g, l_ = max(ch, 0.0), max(-ch, 0.0)
        if i <= 14:
            gain, loss = gain + g / 14, loss + l_ / 14
        else:
            gain, loss = (gain * 13 + g) / 14, (loss * 13 + l_) / 14
        if i >= 14:
            rsi[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return {"c": c, "h": h, "l": lo, "dv": dv, "atr": atr, "rsi": rsi}


def features_at(s: dict, i: int) -> dict | None:
    """Features at the close of day i, using only data up to day i. None without 180 days of history."""
    c, atr, dv = s["c"], s["atr"], s["dv"]
    if i < 180 or c[i] <= 0 or c[i - 20] <= 0 or c[i - 60] <= 0:
        return None
    atr_pct = [atr[j] / c[j] for j in range(i - 119, i + 1) if c[j] > 0]
    now = atr[i] / c[i]
    dv60 = sum(dv[i - 59:i + 1]) / 60
    return {
        "ret20": c[i] / c[i - 20] - 1, "ret60": c[i] / c[i - 60] - 1,
        "from_high": c[i] / max(c[i - 179:i + 1]) - 1,
        "squeeze": sum(1 for x in atr_pct if x < now) / len(atr_pct),   # 0 = calmest of the last 120 days
        "vol_ratio": (sum(dv[i - 6:i + 1]) / 7) / dv60 if dv60 > 0 else 0.0,
        "rsi": s["rsi"][i], "atr_pct": now, "dollar_volume_60d": dv60,
    }


def is_quiet(f: dict | None, p: dict | None = None) -> bool:
    p = p or params()
    if not f or f["rsi"] is None:
        return False
    return (p["ret20_min"] <= f["ret20"] <= p["ret20_max"] and f["ret60"] <= p["ret60_max"]
            and f["squeeze"] <= p["squeeze_max"] and f["vol_ratio"] >= p["vol_ratio_min"]
            and p["rsi_min"] <= f["rsi"] <= p["rsi_max"] and f["dollar_volume_60d"] >= p["min_dollar_volume"])


def chase(f: dict | None, p: dict | None = None) -> str | None:
    """Why buying now would be chasing a pump, or None."""
    p = p or params()
    if not f:
        return None
    if f["ret20"] >= p["chase_ret20"]:
        return f"already up {f['ret20']:+.0%} in 20 days"
    if f["rsi"] is not None and f["rsi"] >= p["chase_rsi"]:
        return f"overbought (daily RSI {f['rsi']:.0f})"
    return None


def score(f: dict) -> float:
    """Rank among quiet coins: the more coiled and the more volume returning, the better."""
    return (1 - f["squeeze"]) + min(f["vol_ratio"], 3.0) / 3


def geometry(s: dict, i: int, hold: int) -> tuple[float, float] | None:
    """(reward, risk) as fractions of price, exactly as horizons.ladder sizes them."""
    a, price = s["atr"][i], s["c"][i]
    if a <= 0 or price <= 0:
        return None
    cap = config.rules()["bot_discipline"]["max_stop_pct"]
    ks = min(setups.K_STOP * math.sqrt(hold / setups.HORIZON), cap * price / a)
    kt = ks * setups.K_TARGET / setups.K_STOP
    return kt * a / price, ks * a / price


def outcome(s: dict, i: int, hold: int = HOLD_DAYS) -> dict | None:
    """Bought at the close of day i: did it reach the target before the stop within `hold` days? None if the data
    doesn't reach that far yet. Both in one bar counts as the stop (conservative)."""
    if i + hold >= len(s["c"]):
        return None
    g = geometry(s, i, hold)
    if not g:
        return None
    reward, risk = g
    entry = s["c"][i]
    tgt, stp = entry * (1 + reward), entry * (1 - risk)
    for j in range(i + 1, i + hold + 1):
        if s["l"][j] <= stp:
            return {"result": "stop", "ret": -risk, "days": j - i}
        if s["h"][j] >= tgt:
            return {"result": "hit", "ret": reward, "days": j - i}
    return {"result": "timeout", "ret": s["c"][i + hold] / entry - 1, "days": hold}


def summarize(outcomes: list[dict], cost: float, hold: int = HOLD_DAYS) -> dict:
    """Hit rate, stop rate and expected value after round-trip costs, in the ladder's terms."""
    n = len(outcomes)
    if not n:
        return {"samples": 0}
    hits = sum(1 for o in outcomes if o["result"] == "hit")
    stops = sum(1 for o in outcomes if o["result"] == "stop")
    ev = sum(o["ret"] for o in outcomes) / n - 2 * cost
    return {"samples": n, "p_target": round(hits / n, 3), "p_stop": round(stops / n, 3),
            "p_timeout": round((n - hits - stops) / n, 3), "ev_pct": round(ev * 100, 2),
            "ev_per_day_pct": round(ev * 100 / hold, 3), "win_rate": round(sum(1 for o in outcomes if o["ret"] > 2 * cost) / n, 3),
            "beats_cash": ev > setups.cash_hurdle(hold)}


def coins() -> list[str]:
    """Every Robinhood coin the bot can trade, stablecoins aside."""
    cr = config.rules()["crypto"]
    skip = set(cr["stablecoins_excluded_from_scan"])
    return [f"{c}-USD" for c in cr["robinhood_us_coins"] if c not in skip]


def _bars(sym: str) -> list[dict]:
    try:
        return setups.daily_bars(sym) or []
    except Exception:
        return []


def scan(hold: int = HOLD_DAYS) -> dict:
    """Every Robinhood coin today: its features, quiet or not, chasing or not, plus the pooled odds of a quiet buy
    measured over all coins' last year. Cached for the market day (daily bars only change once a day)."""
    key = (market_calendar.market_date().isoformat(), hold)
    with _lock:
        if key in _pool_cache:
            return _pool_cache[key]
    syms = coins()
    with ThreadPoolExecutor(max_workers=6) as pool:
        bars = dict(zip(syms, pool.map(_bars, syms)))
    p = params()
    rows, past, missing = {}, [], []
    for sym in syms:
        b = bars[sym]
        if len(b) < 200:
            missing.append(sym)
            continue
        s = series(b)
        for i in range(180, len(b) - hold):
            if is_quiet(features_at(s, i), p):
                o = outcome(s, i, hold)
                if o:
                    past.append(o)
        f = features_at(s, len(b) - 1)
        if f:
            rows[sym] = {"symbol": sym, **{k: round(v, 4) if isinstance(v, float) else v for k, v in f.items()},
                         "quiet": is_quiet(f, p), "chase": chase(f, p), "score": round(score(f), 3),
                         "price": s["c"][-1]}
    cost = config.rules()["fill_model_bps"]["CRYPTOCURRENCY"] / 10_000
    pooled = summarize(past, cost, hold)
    quiet = sorted((r for r in rows.values() if r["quiet"]), key=lambda r: -r["score"])
    out = {"hold_days": hold, "pooled": pooled, "coins_checked": len(rows), "no_history": missing,
           "quiet": quiet, "chasing": {s: r["chase"] for s, r in rows.items() if r["chase"]}, "rows": rows}
    with _lock:
        _pool_cache.clear()
        _pool_cache[key] = out
    return out


def why(r: dict) -> str:
    """One line on why a coin counts as quiet."""
    return (f"quiet coin: 20d {r['ret20']:+.0%}, 60d {r['ret60']:+.0%}, {r['from_high']:+.0%} from its 180-day high, "
            f"calmer than {1 - r['squeeze']:.0%} of its last 120 days, volume {r['vol_ratio']:.1f}x normal, "
            f"RSI {r['rsi']:.0f}")
