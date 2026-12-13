"""Backtest simple Hyperliquid perp rules with real costs: taker fees, hourly funding and spread/impact slippage.

History is Hyperliquid's own free data (hl_data): candles (last 5,000 per interval: about 7 months of 1h bars) and
every hourly funding rate, cached in data/history/hl/ for 6 hours.

Each rule looks at bars up to a close and sets the position for the next bar, filled at that bar's open, so it can't
see the future. Positions are isolated perps at fixed leverage (default 1x), sized from the account each time they
open. Funding is charged or paid every bar on the position's value. A position that loses its whole margin is
liquidated and the coin's account stays at zero.
"""
from __future__ import annotations

import json
import time
import urllib.error
from datetime import datetime, timezone

from . import config, hl_data, ta

TAKER_FEE = 0.00045            # base-tier perp taker fee, per side
FUNDING_PAGE = 500             # rows per fundingHistory reply
BARS_PER_DAY = {"1h": 24, "4h": 6, "1d": 1}
INTERVAL_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
CACHE_SECONDS = 6 * 3600


def _cache_dir():
    d = config.data_dir() / "history" / "hl"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _call(fn, *args):
    """One public-API call, politely spaced; waits and retries once if Hyperliquid says slow down."""
    for attempt in (1, 2):
        try:
            out = fn(*args)
            time.sleep(1.1)        # about 55 calls a minute stays under 1,200 weight a minute
            return out
        except urllib.error.HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            time.sleep(30)


def funding_history(coin: str, start_ms: int, end_ms: int) -> list[dict]:
    rows: list[dict] = []
    while start_ms < end_ms:
        page = _call(hl_data.info, {"type": "fundingHistory", "coin": coin, "startTime": start_ms, "endTime": end_ms})
        if not page:
            break
        rows.extend({"t": r["time"], "rate": float(r["fundingRate"])} for r in page)
        start_ms = page[-1]["time"] + 1
        if len(page) < FUNDING_PAGE:
            break
    return rows


def load(coin: str, interval: str = "1h", days: int | None = None, refresh: bool = False) -> dict | None:
    """Bars plus the funding paid during each bar, as parallel lists: t (ms), o, h, l, c, funding."""
    path = _cache_dir() / f"{coin}_{interval}.json"
    if path.exists() and not refresh and time.time() - path.stat().st_mtime < CACHE_SECONDS:
        return json.loads(path.read_text())
    end = int(config.now_utc().timestamp() * 1000)
    start = end - (days * 86_400_000 if days else 5000 * INTERVAL_MS[interval])
    raw = _call(hl_data.info, {"type": "candleSnapshot",
                               "req": {"coin": coin, "interval": interval, "startTime": start, "endTime": end}})
    if not raw:
        return None
    raw = [r for r in raw if r["t"] + INTERVAL_MS[interval] <= end]     # drop the unfinished bar
    s = {"coin": coin, "interval": interval, "t": [r["t"] for r in raw]}
    for k in "ohlc":
        s[k] = [float(r[k]) for r in raw]
    s["funding"] = align_funding(s["t"], funding_history(coin, s["t"][0], end), INTERVAL_MS[interval])
    path.write_text(json.dumps(s))
    return s


def align_funding(bar_t: list[int], funding: list[dict], step_ms: int) -> list[float]:
    """Sum of hourly funding rates whose time falls inside each bar [t, t + step)."""
    out, j = [0.0] * len(bar_t), 0
    funding = sorted(funding, key=lambda r: r["t"])
    for i, t in enumerate(bar_t):
        while j < len(funding) and funding[j]["t"] < t:
            j += 1
        while j < len(funding) and funding[j]["t"] < t + step_ms:
            out[i] += funding[j]["rate"]
            j += 1
    return out


def book_slippage(coin: str, usd: float) -> float:
    """Average cost per side (fraction of mid) of a `usd` market order against today's book: half spread + impact."""
    b = hl_data.book(coin)

    def walk(levels):
        left, cost = usd, 0.0
        for lv in levels:
            take = min(left, lv["px"] * lv["sz"])
            cost += take * abs(lv["px"] / b["mid"] - 1)
            left -= take
            if left <= 0:
                return cost / usd
        return (cost + left * abs(levels[-1]["px"] / b["mid"] - 1)) / usd   # beyond 20 levels: assume the last
    return (walk(b["asks"]) + walk(b["bids"])) / 2


# ---------------------------------------------------------------- rules: position for the next bar from data to close i

def rsi_series(closes: list[float], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    gain = loss = 0.0
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        g, l_ = max(d, 0.0), max(-d, 0.0)
        if i <= n:
            gain, loss = gain + g / n, loss + l_ / n
        else:
            gain, loss = (gain * (n - 1) + g) / n, (loss * (n - 1) + l_) / n
        if i >= n:
            out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


def rule_trend(s: dict, bpd: int, long_only: bool = False, fast_d: int = 7, slow_d: int = 30) -> list[int]:
    """Long when the 7-day EMA is above the 30-day EMA, short (or flat) when below."""
    f, sl = ta.ema(s["c"], fast_d * bpd), ta.ema(s["c"], slow_d * bpd)
    warm = slow_d * bpd
    return [0 if i < warm else (1 if f[i] > sl[i] else (0 if long_only else -1)) for i in range(len(s["c"]))]


def rule_breakout(s: dict, bpd: int, entry_d: int = 20, exit_d: int = 10) -> list[int]:
    """Turtle-style: long on a new 20-day high, short on a new 20-day low, out on a 10-day low/high against it."""
    ne, nx, pos, out = entry_d * bpd, exit_d * bpd, 0, []
    for i in range(len(s["c"])):
        if i >= ne:
            c = s["c"][i]
            if pos == 1 and c < min(s["l"][i - nx:i]) or pos == -1 and c > max(s["h"][i - nx:i]):
                pos = 0
            if pos != 1 and c > max(s["h"][i - ne:i]):
                pos = 1
            elif pos != -1 and c < min(s["l"][i - ne:i]):
                pos = -1
        out.append(pos)
    return out


def rule_funding_fade(s: dict, bpd: int, short_apr: float = 0.30, long_apr: float = -0.10) -> list[int]:
    """Lean against crowded leverage and collect funding: short when the last day's funding runs above 30% a year,
    long when it is below -10%; exit when it falls back to the 11% baseline (short) or turns positive (long)."""
    pos, out = 0, []
    for i in range(len(s["c"])):
        if i >= bpd:
            apr = sum(s["funding"][i - bpd + 1:i + 1]) * 365
            if pos == -1 and apr < 0.11 or pos == 1 and apr > 0:
                pos = 0
            if pos == 0:
                pos = -1 if apr > short_apr else 1 if apr < long_apr else 0
        out.append(pos)
    return out


def rule_rsi_revert(s: dict, bpd: int, low: float = 25, high: float = 75) -> list[int]:
    """Buy oversold (RSI under 25), short overbought (over 75), exit when RSI crosses back through 50."""
    r, pos, out = rsi_series(s["c"]), 0, []
    for x in r:
        if x is not None:
            if pos == 1 and x > 50 or pos == -1 and x < 50:
                pos = 0
            if pos == 0:
                pos = 1 if x < low else -1 if x > high else 0
        out.append(pos)
    return out


def rule_hold_long(s: dict, bpd: int) -> list[int]:
    return [1] * len(s["c"])


RULES = {
    "trend 7/30-day EMA, long or short": rule_trend,
    "trend 7/30-day EMA, long only": lambda s, bpd: rule_trend(s, bpd, long_only=True),
    "20-day breakout, long or short": rule_breakout,
    "funding fade": rule_funding_fade,
    "RSI reversion (25/75)": rule_rsi_revert,
    "hold long perp": rule_hold_long,
}


# ---------------------------------------------------------------- simulator

def simulate(s: dict, target: list[int], start: int = 0, fee: float = TAKER_FEE, slip: float = 0.0,
             leverage: float = 1.0) -> dict:
    """Run one coin's positions from bar `start` with an account of 1.0. target[i] is decided at close i and filled
    at open i + 1. Returns the equity curve (at each close from `start`) and a cost and trade breakdown."""
    cash, qty, entry, trade_acc = 1.0, 0.0, 0.0, 0.0
    fees = funding = slipped = 0.0
    trades: list[float] = []
    curve: list[float] = []
    held = 0
    liquidated = False
    want = 0
    for i in range(start, len(s["c"])):
        if liquidated:
            curve.append(0.0)
            continue
        cur = (qty > 0) - (qty < 0)
        if want != cur:
            px = s["o"][i]
            if qty:                                  # close
                fill = px * (1 - slip * cur)
                pnl = qty * (fill - entry)
                f = abs(qty) * fill * fee
                cash += pnl - f
                fees, slipped = fees + f, slipped + abs(qty) * px * slip
                trades.append(trade_acc + pnl - f)
                qty = 0.0
            if want:                                 # open
                fill = px * (1 + slip * want)
                qty = want * leverage * cash / fill
                f = abs(qty) * fill * fee
                cash -= f
                fees, slipped = fees + f, slipped + abs(qty) * px * slip
                entry, trade_acc = fill, -f
        if qty:
            held += 1
            pay = qty * s["c"][i] * s["funding"][i]   # positive funding: longs pay
            cash -= pay
            funding += pay
            trade_acc -= pay
            worst = s["l"][i] if qty > 0 else s["h"][i]
            if cash + qty * (worst - entry) <= 0:
                liquidated, qty = True, 0.0
                trades.append(-1.0)
                curve.append(0.0)
                continue
        curve.append(cash + qty * (s["c"][i] - entry))
        want = target[i]
    return {"curve": curve, "fees": fees, "funding": funding, "slippage": slipped, "trades": trades,
            "exposure": held / max(1, len(curve)), "liquidated": liquidated}


def max_drawdown(curve: list[float]) -> float:
    peak, dd = 0.0, 0.0
    for v in curve:
        peak = max(peak, v)
        if peak > 0:
            dd = min(dd, v / peak - 1)
    return dd


def portfolio(results: list[dict]) -> dict:
    """Equal-weight: each coin starts with 1/N of the account and runs its own position."""
    n = len(results)
    curve = [sum(r["curve"][i] for r in results) / n for i in range(len(results[0]["curve"]))]
    trades = [t / n for r in results for t in r["trades"]]
    return {"curve": curve, "fees": sum(r["fees"] for r in results) / n,
            "funding": sum(r["funding"] for r in results) / n,
            "slippage": sum(r["slippage"] for r in results) / n, "trades": trades,
            "exposure": sum(r["exposure"] for r in results) / n,
            "liquidated": sum(r["liquidated"] for r in results)}


def thirds(curve: list[float]) -> list[float]:
    k = len(curve) // 3
    cuts = [0, k, 2 * k, len(curve) - 1]
    return [curve[cuts[j + 1]] / curve[cuts[j]] - 1 if curve[cuts[j]] else -1.0 for j in range(3)]


def iso_day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()
