"""Technical-analysis toolkit: standard indicators, market regime, and four classic strategy signals.

Pure, deterministic math over OHLCV bars ({"t","o","h","l","c","v"}). The models get these results like tool
outputs; they never have to compute an indicator themselves. Formulas follow the usual textbook definitions
(Wilder's RSI/ATR/ADX, Appel's MACD, Bollinger Bands, Lane's stochastic, Granville's OBV).
"""
from __future__ import annotations

import math


# ------------------------------------------------------------------ building blocks
def _closes(bars): return [float(b["c"]) for b in bars if b.get("c") is not None]


def ema(values: list[float], n: int) -> list[float]:
    if not values:
        return []
    k, out = 2 / (n + 1), [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def sma(values: list[float], n: int) -> float | None:
    return sum(values[-n:]) / n if len(values) >= n else None


def wilder(values: list[float], n: int) -> list[float]:
    """Wilder smoothing (RMA)."""
    if len(values) < n:
        return []
    out = [sum(values[:n]) / n]
    for v in values[n:]:
        out.append((out[-1] * (n - 1) + v) / n)
    return out


def rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) <= n:
        return None
    gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = wilder(gains, n)[-1], wilder(losses, n)[-1]
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def macd(closes: list[float], fast=12, slow=26, signal=9) -> dict | None:
    if len(closes) < slow + signal:
        return None
    line = [a - b for a, b in zip(ema(closes, fast), ema(closes, slow))]
    sig = ema(line, signal)
    hist = [a - b for a, b in zip(line, sig)]
    cross = "bullish cross" if hist[-2] <= 0 < hist[-1] else "bearish cross" if hist[-2] >= 0 > hist[-1] else None
    return {"macd": line[-1], "signal": sig[-1], "hist": hist[-1], "hist_rising": hist[-1] > hist[-2], "cross": cross}


def bollinger(closes: list[float], n=20, k=2.0) -> dict | None:
    if len(closes) < n:
        return None
    w = closes[-n:]
    mid = sum(w) / n
    sd = math.sqrt(sum((x - mid) ** 2 for x in w) / n)
    up, lo = mid + k * sd, mid - k * sd
    return {"mid": mid, "upper": up, "lower": lo, "pct_b": (closes[-1] - lo) / (up - lo) if up > lo else 0.5,
            "bandwidth_pct": (up - lo) / mid * 100 if mid else 0.0}


def true_ranges(bars) -> list[float]:
    out = []
    for i in range(1, len(bars)):
        h, l, pc = float(bars[i]["h"] or bars[i]["c"]), float(bars[i]["l"] or bars[i]["c"]), float(bars[i - 1]["c"])
        out.append(max(h - l, abs(h - pc), abs(l - pc)))
    return out


def atr(bars, n=14) -> float | None:
    tr = true_ranges(bars)
    w = wilder(tr, n)
    return w[-1] if w else None


def adx(bars, n=14) -> dict | None:
    if len(bars) < 2 * n + 1:
        return None
    pdm, ndm = [], []
    for i in range(1, len(bars)):
        up = float(bars[i]["h"] or bars[i]["c"]) - float(bars[i - 1]["h"] or bars[i - 1]["c"])
        dn = float(bars[i - 1]["l"] or bars[i - 1]["c"]) - float(bars[i]["l"] or bars[i]["c"])
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
    tr = wilder(true_ranges(bars), n)
    p, m = wilder(pdm, n), wilder(ndm, n)
    L = min(len(tr), len(p), len(m))
    pdi = [100 * p[i] / tr[i] if tr[i] else 0 for i in range(L)]
    ndi = [100 * m[i] / tr[i] if tr[i] else 0 for i in range(L)]
    dx = [100 * abs(a - b) / (a + b) if (a + b) else 0 for a, b in zip(pdi, ndi)]
    a = wilder(dx, n)
    return {"adx": a[-1], "plus_di": pdi[-1], "minus_di": ndi[-1]} if a else None


def stochastic(bars, n=14, d=3) -> dict | None:
    if len(bars) < n + d:
        return None
    ks = []
    for i in range(len(bars) - d, len(bars)):
        w = bars[i - n + 1:i + 1]
        hi = max(float(b["h"] or b["c"]) for b in w)
        lo = min(float(b["l"] or b["c"]) for b in w)
        ks.append(100 * (float(bars[i]["c"]) - lo) / (hi - lo) if hi > lo else 50.0)
    return {"k": ks[-1], "d": sum(ks) / d}


def obv_slope(bars, n=20) -> float | None:
    if len(bars) < n + 1:
        return None
    obv, series = 0.0, []
    for i in range(1, len(bars)):
        v = float(bars[i].get("v") or 0)
        obv += v if bars[i]["c"] > bars[i - 1]["c"] else -v if bars[i]["c"] < bars[i - 1]["c"] else 0
        series.append(obv)
    w = series[-n:]
    scale = sum(abs(float(b.get("v") or 0)) for b in bars[-n:]) or 1.0
    return (w[-1] - w[0]) / scale  # -1..+1: share of volume on up bars vs down bars


def volume_z(bars, n=20) -> float | None:
    vols = [float(b.get("v") or 0) for b in bars]
    if len(vols) < n + 1 or not any(vols[-n - 1:-1]):
        return None
    w = vols[-n - 1:-1]
    mu = sum(w) / n
    sd = math.sqrt(sum((x - mu) ** 2 for x in w) / n) or 1.0
    return (vols[-1] - mu) / sd


def pivots(bars, look=3, keep=3) -> dict:
    """Recent swing highs (resistance) and lows (support)."""
    highs, lows = [], []
    for i in range(look, len(bars) - look):
        h, l = float(bars[i]["h"] or bars[i]["c"]), float(bars[i]["l"] or bars[i]["c"])
        if all(h >= float(bars[j]["h"] or bars[j]["c"]) for j in range(i - look, i + look + 1)):
            highs.append(h)
        if all(l <= float(bars[j]["l"] or bars[j]["c"]) for j in range(i - look, i + look + 1)):
            lows.append(l)
    price = float(bars[-1]["c"])
    return {"resistance": sorted([h for h in highs if h > price])[:keep],
            "support": sorted([l for l in lows if l < price], reverse=True)[:keep]}


def candle_pattern(bars) -> str | None:
    if len(bars) < 2:
        return None
    o, h, l, c = (float(bars[-1][k] or bars[-1]["c"]) for k in ("o", "h", "l", "c"))
    po, pc = float(bars[-2]["o"] or bars[-2]["c"]), float(bars[-2]["c"])
    body, rng = abs(c - o), max(h - l, 1e-12)
    upper, lower = h - max(o, c), min(o, c) - l
    if pc < po and c > o and c >= po and o <= pc:
        return "bullish engulfing"
    if pc > po and c < o and c <= po and o >= pc:
        return "bearish engulfing"
    if body / rng < 0.1:
        return "doji (indecision)"
    if lower > 2 * body and upper < body:
        return "hammer (possible bottom)"
    if upper > 2 * body and lower < body:
        return "shooting star (possible top)"
    return None


def resample(bars, k: int) -> list[dict]:
    """Combine k consecutive bars (e.g. 4 x 15m = 1h)."""
    out = []
    for i in range(0, len(bars) - len(bars) % k, k):
        w = bars[i:i + k]
        out.append({"t": w[-1]["t"], "o": w[0]["o"] or w[0]["c"], "h": max(float(b["h"] or b["c"]) for b in w),
                    "l": min(float(b["l"] or b["c"]) for b in w), "c": w[-1]["c"],
                    "v": sum(float(b.get("v") or 0) for b in w)})
    return out


def donchian_position(bars, n: int) -> float | None:
    """Where the close sits in its n-bar channel, scaled to -1 (at the low) .. +1 (at/above the high)."""
    if len(bars) < n + 1:
        return None
    w = bars[-n - 1:-1]
    hi, lo = max(float(b["h"] or b["c"]) for b in w), min(float(b["l"] or b["c"]) for b in w)
    c = float(bars[-1]["c"])
    return max(-1.0, min(1.0, (c - lo) / (hi - lo) * 2 - 1)) if hi > lo else 0.0


def trend_of(closes) -> str | None:
    if len(closes) < 50:
        e = ema(closes, 9) if len(closes) >= 9 else None
        return None if not e else ("up" if closes[-1] > e[-1] else "down")
    e21, e50 = ema(closes, 21)[-1], ema(closes, 50)[-1]
    return "up" if closes[-1] > e21 > e50 else "down" if closes[-1] < e21 < e50 else "sideways"


# ------------------------------------------------------------------ analysis + strategies
def analyze(bars_15m: list[dict], daily: list[dict] | None = None) -> dict | None:
    bars = [b for b in bars_15m if b.get("c") is not None]
    if len(bars) < 60:
        return None
    c = _closes(bars)
    price = c[-1]
    r, m, bb, a = rsi(c), macd(c), bollinger(c), atr(bars)
    x, st = adx(bars), stochastic(bars)
    hour = resample(bars, 4)
    dc = _closes(daily or [])
    hi20, lo20 = max(float(b["h"] or b["c"]) for b in bars[-21:-1]), min(float(b["l"] or b["c"]) for b in bars[-21:-1])
    vz = volume_z(bars)
    regime = ("trending " + ("up" if x["plus_di"] > x["minus_di"] else "down")) if x and x["adx"] >= 25 else \
             "ranging" if x and x["adx"] < 20 else "transitioning"
    tf = {"15m": trend_of(c), "1h": trend_of(_closes(hour)), "daily": trend_of(dc) if dc else None}
    out = {
        "price": price, "regime": regime, "trend_by_timeframe": tf,
        "rsi14": round(r, 1) if r is not None else None,
        "macd": {k: (round(v, 6) if isinstance(v, float) else v) for k, v in (m or {}).items()},
        "bollinger_pct_b": round(bb["pct_b"], 2) if bb else None,
        "bollinger_bandwidth_pct": round(bb["bandwidth_pct"], 2) if bb else None,
        "atr14": a, "atr_pct": round(a / price * 100, 3) if a else None,
        "adx14": round(x["adx"], 1) if x else None,
        "stochastic_k": round(st["k"], 1) if st else None,
        "obv_slope": round(obv_slope(bars) or 0, 2),
        "volume_z": round(vz, 2) if vz is not None else None,
        "breakout": "above 20-bar high" if price > hi20 else "below 20-bar low" if price < lo20 else None,
        "levels": {k: [round(v, 6) for v in vs] for k, vs in pivots(bars).items()},
        "candle": candle_pattern(bars),
        "roc_10bars_pct": round((price / c[-11] - 1) * 100, 2),
    }
    if len(dc) >= 30:
        out["daily"] = {"rsi14": round(rsi(dc) or 0, 1), "roc_20d_pct": round((dc[-1] / dc[-21] - 1) * 100, 2),
                        "from_high_pct": round((dc[-1] / max(dc) - 1) * 100, 1),
                        "from_low_pct": round((dc[-1] / min(dc) - 1) * 100, 1)}
    ens = [v for v in (donchian_position(hour, 20), donchian_position(hour, 55),
                       donchian_position(daily or [], 20), donchian_position(daily or [], 55)) if v is not None]
    out["donchian_ensemble"] = round(sum(ens) / len(ens), 2) if ens else None
    out["signals"] = strategies(out)
    return out


def strategies(t: dict) -> dict:
    """Four classic strategies -> signal in [-1, 1] with a one-line reason; composite weighted by regime."""
    sig = {}
    m, tf, rsi_, pb = t["macd"], t["trend_by_timeframe"], t["rsi14"], t["bollinger_pct_b"]
    # 1. Trend following: aligned timeframes + MACD + trend strength
    ups = sum(1 for v in tf.values() if v == "up")
    downs = sum(1 for v in tf.values() if v == "down")
    s = (ups - downs) / max(1, sum(1 for v in tf.values() if v))
    if m:
        s += 0.3 if m.get("hist", 0) > 0 else -0.3
    if (t["adx14"] or 0) < 20:
        s *= 0.5
    sig["trend_following"] = {"signal": round(max(-1, min(1, s)), 2),
                              "why": f"trends {tf}, MACD histogram {'positive' if m and m.get('hist', 0) > 0 else 'negative'}, ADX {t['adx14']}"}
    # 2. Mean reversion: oversold/overbought vs the bands, best in ranges
    s = 0.0
    if rsi_ is not None and pb is not None:
        if rsi_ < 30 and pb < 0.1:
            s = 0.8
        elif rsi_ < 40 and pb < 0.25:
            s = 0.4
        elif rsi_ > 70 and pb > 0.9:
            s = -0.8
        elif rsi_ > 60 and pb > 0.75:
            s = -0.4
    sig["mean_reversion"] = {"signal": s, "why": f"RSI {rsi_}, Bollinger %B {pb}"}
    # 3. Breakout: new 20-bar high/low confirmed by volume
    vz = t["volume_z"] or 0
    s = (0.9 if vz > 1.5 else 0.5) if t["breakout"] == "above 20-bar high" else \
        (-0.9 if vz > 1.5 else -0.5) if t["breakout"] == "below 20-bar low" else 0.0
    sig["breakout"] = {"signal": s, "why": f"{t['breakout'] or 'inside its 20-bar range'}, volume z {t['volume_z']}"}
    # 4. Momentum: rate of change + OBV + daily trend
    s = max(-1, min(1, (t["roc_10bars_pct"] / (3 * (t["atr_pct"] or 1))) + 0.5 * (t["obv_slope"] or 0)))
    if t.get("daily"):
        s = 0.7 * s + 0.3 * max(-1, min(1, t["daily"]["roc_20d_pct"] / 15))
    sig["momentum"] = {"signal": round(s, 2), "why": f"10-bar change {t['roc_10bars_pct']}%, OBV slope {t['obv_slope']}"}
    # 5. Donchian channel ensemble (the trend rule with the strongest published crypto evidence)
    d = t.get("donchian_ensemble")
    sig["donchian_trend"] = {"signal": d if d is not None else 0.0,
                             "why": f"position in 20/55-bar hourly and daily channels: {d}"}
    weights = ({"trend_following": 0.25, "donchian_trend": 0.25, "breakout": 0.2, "momentum": 0.2, "mean_reversion": 0.1}
               if t["regime"].startswith("trending") else
               {"trend_following": 0.1, "donchian_trend": 0.1, "breakout": 0.15, "momentum": 0.15, "mean_reversion": 0.5}
               if t["regime"] == "ranging" else
               {"trend_following": 0.2, "donchian_trend": 0.2, "breakout": 0.2, "momentum": 0.2, "mean_reversion": 0.2})
    comp = sum(sig[k]["signal"] * w for k, w in weights.items())
    best = max(weights, key=lambda k: abs(sig[k]["signal"]) * weights[k])
    label = ("strong buy" if comp > 0.5 else "buy" if comp > 0.2 else "strong sell" if comp < -0.5 else
             "sell" if comp < -0.2 else "neutral")
    a = t["atr14"] or 0
    return {**sig, "composite": round(comp * 100), "label": label, "best_fit_strategy": best,
            "regime_weights": weights,
            "long_stop_2atr": round(t["price"] - 2 * a, 6) if a else None,
            "long_target_3atr": round(t["price"] + 3 * a, 6) if a else None}


def brief(t: dict | None) -> dict | None:
    """Compact version for prompts."""
    if not t:
        return None
    s = t["signals"]
    return {"composite_score": s["composite"], "label": s["label"], "regime": t["regime"],
            "best_fit_strategy": s["best_fit_strategy"], "trends": t["trend_by_timeframe"], "rsi14": t["rsi14"],
            "macd_hist": t["macd"].get("hist"), "macd_cross": t["macd"].get("cross"), "adx14": t["adx14"],
            "bollinger_pct_b": t["bollinger_pct_b"], "stochastic_k": t["stochastic_k"], "volume_z": t["volume_z"],
            "breakout": t["breakout"], "candle": t["candle"], "support": t["levels"]["support"][:2],
            "resistance": t["levels"]["resistance"][:2], "atr_pct": t["atr_pct"], "daily": t.get("daily"),
            "strategy_signals": {k: s[k]["signal"] for k in ("trend_following", "donchian_trend", "mean_reversion",
                                                             "breakout", "momentum")},
            "suggested_stop": s["long_stop_2atr"], "suggested_target": s["long_target_3atr"]}
