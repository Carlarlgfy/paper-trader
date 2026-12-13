"""Trade setups with measured odds: expected value from each symbol's own history, and instrument comparison.

For the current trend state, look back over ~a year of daily bars at every day in the SAME state and count how often
price reached the target (3 x ATR) before the stop (2 x ATR) within 5 days. That hit rate (not a guess) gives
expected value after costs. The same move is then priced as spot, futures (return on margin) and options (return
on premium). Past behavior is no guarantee; small samples are flagged.
"""
from __future__ import annotations

import math
import threading
from datetime import datetime, timezone

from . import config, market_calendar, marketdata, options, ta

K_TARGET, K_STOP, HORIZON = 3.0, 2.0, 5
FUTURE_PROXY = {"BTC-USD": "/MBT", "ETH-USD": "/MET", "SPY": "/MES", "VOO": "/MES", "QQQ": "/MNQ", "IWM": "/M2K",
                "DIA": "/MYM", "GLD": "/MGC", "USO": "/MCL"}
_daily_cache: dict[tuple[str, str], list[dict]] = {}
_lock = threading.Lock()


def daily_bars(symbol: str) -> list[dict]:
    """~1 year of daily OHLCV: Coinbase for crypto (falls back to Yahoo), Yahoo for stocks/ETFs. Cached per day."""
    key = (symbol, market_calendar.market_date().isoformat())
    with _lock:
        if key in _daily_cache:
            return _daily_cache[key]
    bars: list[dict] = []
    if symbol.endswith("-USD"):
        try:
            raw = marketdata.http_json(f"https://api.exchange.coinbase.com/products/{symbol}/candles?granularity=86400",
                                       headers=marketdata.UA)
            bars = [{"t": datetime.fromtimestamp(r[0], timezone.utc).isoformat(), "o": r[3], "h": r[2], "l": r[1],
                     "c": r[4], "v": r[5]} for r in sorted(raw or [], key=lambda r: r[0])]
        except Exception:
            bars = []
    if len(bars) < 60:
        raw = marketdata.http_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1y&interval=1d",
                                   headers=marketdata.UA)
        r = raw["chart"]["result"][0]
        q = r["indicators"]["quote"][0]
        bars = [{"t": datetime.fromtimestamp(ts, timezone.utc).isoformat(), "o": q["open"][i], "h": q["high"][i],
                 "l": q["low"][i], "c": q["close"][i], "v": q["volume"][i]}
                for i, ts in enumerate(r.get("timestamp") or []) if q["close"][i] is not None]
    with _lock:
        _daily_cache[key] = bars
    return bars


def _series(bars):
    c = [float(b["c"]) for b in bars]
    tr = [0.0] + ta.true_ranges(bars)
    atr, a = [], None
    for i, v in enumerate(tr):
        a = v if a is None else (a * 13 + v) / 14 if i >= 1 else v
        atr.append(a)
    return c, ta.ema(c, 20), ta.ema(c, 50), atr


def _state(c, e20, e50, i) -> str:
    return "up" if c[i] > e20[i] > e50[i] else "down" if c[i] < e20[i] < e50[i] else "side"


def base_rates(bars: list[dict], direction: int, k_target=K_TARGET, k_stop=K_STOP, horizon=HORIZON) -> dict:
    """Outcomes of past setups in the same trend state. direction +1 long, -1 short."""
    c, e20, e50, atr = _series(bars)
    n = len(c)
    now_state = _state(c, e20, e50, n - 1)
    hits = stops = 0
    timeouts: list[float] = []
    for i in range(60, n - horizon):
        if _state(c, e20, e50, i) != now_state or atr[i] <= 0:
            continue
        entry, a = c[i], atr[i]
        tgt, stp = entry + direction * k_target * a, entry - direction * k_stop * a
        outcome = None
        for j in range(i + 1, i + horizon + 1):
            hi, lo = float(bars[j]["h"] or c[j]), float(bars[j]["l"] or c[j])
            stop_hit = lo <= stp if direction > 0 else hi >= stp
            tgt_hit = hi >= tgt if direction > 0 else lo <= tgt
            if stop_hit:          # both in one bar: assume the stop came first (conservative)
                outcome = "stop"
                break
            if tgt_hit:
                outcome = "hit"
                break
        if outcome == "hit":
            hits += 1
        elif outcome == "stop":
            stops += 1
        else:
            timeouts.append(direction * (c[i + horizon] / entry - 1))
    total = hits + stops + len(timeouts)
    return {"state": now_state, "samples": total, "p_target": hits / total if total else None,
            "p_stop": stops / total if total else None, "p_timeout": len(timeouts) / total if total else None,
            "avg_timeout_return": sum(timeouts) / len(timeouts) if timeouts else 0.0}


def setup(symbol: str, quote: dict, bars: list[dict], plan: dict, market_open: bool, options_ok: bool) -> dict | None:
    """Long and short setups with expected value for spot, futures and options where tradable."""
    if len(bars) < 80 or not quote.get("price"):
        return None
    price = float(quote["price"])
    c, _, _, atr = _series(bars)
    a = atr[-1]
    if a <= 0:
        return None
    reward, risk = K_TARGET * a / price, K_STOP * a / price
    itype = quote.get("instrument_type")
    book = config.rules()
    cost = 2 * book["fill_model_bps"].get(itype or "", book["fill_model_bps"]["default"]) / 10_000
    out = {"symbol": symbol, "price": price, "daily_atr_pct": round(a / price * 100, 2), "horizon_days": HORIZON,
           "directions": {}}
    for d, name in ((1, "long"), (-1, "short")):
        br = base_rates(bars, d)
        if br["p_target"] is None:
            continue
        move_ev = (br["p_target"] * reward - br["p_stop"] * risk + br["p_timeout"] * br["avg_timeout_return"])
        e = {"trend_state": br["state"], "samples": br["samples"], "low_confidence": br["samples"] < 20,
             "p_target": round(br["p_target"], 3), "p_stop": round(br["p_stop"], 3),
             "entry": round(price, 6), "target": round(price + d * K_TARGET * a, 6), "stop": round(price - d * K_STOP * a, 6),
             "reward_pct": round(reward * 100, 2), "risk_pct": round(risk * 100, 2),
             "reward_to_risk": round(reward / risk, 2), "move_ev_pct": round(move_ev * 100, 2), "instruments": {}}
        e["kelly_pct"] = round(kelly([(br["p_target"], reward), (br["p_stop"], -risk),
                                      (br["p_timeout"], br["avg_timeout_return"])], cost) * 100, 1)
        hurdle = cash_hurdle(HORIZON)
        e["beats_cash"] = (move_ev - cost) > hurdle
        e["cash_hurdle_pct"] = round(hurdle * 100, 3)
        spot_ok = d == 1 or (itype in ("EQUITY", "ETF"))  # crypto can't be shorted spot
        if spot_ok:
            e["instruments"]["spot" if d == 1 else "short_sale"] = {
                "ev_pct_of_position": round((move_ev - cost) * 100, 2),
                "note": "fractional shares/coins" if d == 1 else "needs a margin account"}
        fut = FUTURE_PROXY.get(symbol)
        if fut:
            spec = book["futures"]["contracts"][fut.lstrip("/")]
            notional = price * spec["multiplier"] if symbol.endswith("-USD") else None
            lev = (notional / spec["initial_margin"]) if notional else None
            fee_pct = 2 * (book["futures"]["commission_per_side"] + spec["exchange_fee"]) / spec["initial_margin"]
            e["instruments"]["futures"] = {
                "contract": fut, "margin_per_contract": spec["initial_margin"],
                "ev_pct_of_margin": round((move_ev * lev - fee_pct) * 100, 1) if lev else None,
                "note": "whole contracts; losses can exceed half the margin quickly" + ("" if lev else
                        " (index future tracks this ETF's index)")}
        if options_ok and itype in ("EQUITY", "ETF"):
            try:
                right = "C" if d == 1 else "P"
                sym = options.choose_contract(symbol, right, price)
                vol = max(0.12, min(2.5, _realized_vol(c) * 1.1))
                q0 = options.quote(sym, price, vol=vol)
                days_left = (options.parse(sym)["expiry"] - market_calendar.market_date()).days
                rem = max(days_left - HORIZON * 7 / 5, 1) / 365

                def val(s):
                    return options.black_scholes(s, options.parse(sym)["strike"], rem, vol, 0.04, right)["price"]
                prem = q0["ask"]
                outcomes = (br["p_target"] * (val(price + d * K_TARGET * a) - prem)
                            + br["p_stop"] * (val(price - d * K_STOP * a) - prem)
                            + br["p_timeout"] * (val(price * (1 + d * br["avg_timeout_return"])) - prem))
                e["instruments"]["option"] = {"contract": options.describe(sym), "cost_per_contract": q0["contract_cost"],
                                              "ev_pct_of_premium": round(outcomes / prem * 100, 1) if prem else None,
                                              "max_loss": "the premium paid"}
            except Exception:
                pass
        out["directions"][name] = e
    evs = [(n, v["move_ev_pct"]) for n, v in out["directions"].items()
           if n == "long" or itype in ("EQUITY", "ETF") or FUTURE_PROXY.get(symbol)]
    if evs:
        best = max(evs, key=lambda x: x[1])
        out["best"] = {"direction": best[0], "move_ev_pct": best[1]}
    return out


def kelly(outcomes: list[tuple[float, float]], cost: float = 0.0) -> float:
    """Fractional Kelly (mean / variance) over the same outcomes that define expected value:
    [(probability, return), ...] for target, stop and timeout. Uses the SAME numbers as the EV, so a positive
    expected value always means a positive size and a negative one means zero (no contradiction)."""
    m = sum(p * r for p, r in outcomes) - cost
    var = sum(p * r * r for p, r in outcomes) - (m + cost) ** 2
    if m <= 0 or var <= 0:
        return 0.0
    return min(1.0, m / var * config.rules()["sizing"]["kelly_fraction"])


def cash_hurdle(days: int) -> float:
    """What idle cash earns over the holding period: every trade must beat this after costs."""
    return config.rules()["cash"]["yield_apy"] * days / 365


def _realized_vol(closes: list[float]) -> float:
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, len(closes) - 90), len(closes)) if closes[i - 1] > 0]
    if len(rets) < 10:
        return 0.5
    m = sum(rets) / len(rets)
    return math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(365 if len(rets) else 252)


def brief(s: dict | None) -> dict | None:
    if not s:
        return None
    return {"best": s.get("best"), "daily_atr_pct": s["daily_atr_pct"], "horizon_days": s["horizon_days"],
            **{n: {k: v[k] for k in ("p_target", "p_stop", "samples", "low_confidence", "reward_pct", "risk_pct", "reward_to_risk",
                                     "move_ev_pct", "kelly_pct", "beats_cash", "cash_hurdle_pct", "target", "stop",
                                     "instruments")} for n, v in s["directions"].items()}}
