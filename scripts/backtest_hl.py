#!/usr/bin/env python3
"""Backtest: simple Hyperliquid perp rules after real costs, compared with buying Bitcoin and holding.

Usage:  .venv/bin/python scripts/backtest_hl.py [--coins BTC,ETH,SOL] [--top 8] [--interval 1h] [--size 1000]
                                               [--leverage 1] [--slip-bps X] [--by-coin] [--refresh] [--json]

Data: Hyperliquid's free public API, no key: the last 5,000 candles (1h: about 7 months; 4h: about 2 years) and every
hourly funding rate, cached in data/history/hl/ for 6 hours. The first run takes a few minutes (rate limits).
Costs: 0.045% taker fee each side, the real hourly funding, and slippage measured on today's order book for a
--size dollar order (half the spread plus impact). Every rule decides at a bar's close and fills at the next open.
Each coin gets an equal slice of the account. The first 30 days are warm-up for the indicators, so every rule and
the benchmarks start on the same bar.
Caveats: only coins listed TODAY (survivorship); today's spread stands in for the past one; the window is short.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trader import config, hl_backtest as bt, hl_data  # noqa: E402

WARMUP_DAYS = 30


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--coins", help="comma-separated, e.g. BTC,ETH,SOL (default: BTC plus the most traded)")
    ap.add_argument("--top", type=int, default=8, help="how many of the most-traded perps by 24h volume")
    ap.add_argument("--interval", default="1h", choices=sorted(bt.BARS_PER_DAY))
    ap.add_argument("--size", type=float, default=1000, help="order size in dollars, for slippage")
    ap.add_argument("--slip-bps", type=float, help="fixed slippage per side instead of the measured one")
    ap.add_argument("--leverage", type=float, default=1.0)
    ap.add_argument("--by-coin", action="store_true", help="also show every rule on every coin")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--json", action="store_true", help="save the results in data/backtests/")
    a = ap.parse_args()
    bpd = bt.BARS_PER_DAY[a.interval]

    if a.coins:
        coins = [c.strip().upper() for c in a.coins.split(",") if c.strip()]
    else:
        ctx = hl_data.perp_contexts()
        ranked = sorted(ctx, key=lambda c: ctx[c]["day_volume_usd"] or 0, reverse=True)
        coins = ["BTC"] + [c for c in ranked if c != "BTC"][:a.top - 1]
    if "BTC" not in coins:
        coins.insert(0, "BTC")

    print(f"Loading {a.interval} history and funding for {', '.join(coins)} ...", flush=True)
    series = {}
    for c in coins:
        s = bt.load(c, a.interval, refresh=a.refresh)
        if s and len(s["c"]) > (WARMUP_DAYS + 30) * bpd:
            series[c] = s
    btc_t = series["BTC"]["t"]
    t0 = max(s["t"][0] for s in series.values())
    t1 = min(s["t"][-1] for s in series.values())
    window = [t for t in btc_t if t0 <= t <= t1]
    dropped = []
    for c, s in list(series.items()):
        i0, i1 = s["t"].index(t0), s["t"].index(t1) + 1
        if s["t"][i0:i1] != window:
            dropped.append(c)                       # gaps in its bars: can't line it up with the others
            del series[c]
            continue
        series[c] = {k: (v[i0:i1] if isinstance(v, list) else v) for k, v in s.items()}
    start = WARMUP_DAYS * bpd
    if len(window) <= start + bpd:
        sys.exit("Not enough shared history; try fewer coins or --interval 4h.")
    if dropped:
        print(f"Left out (too new or gaps in history): {', '.join(dropped)}")

    slip = {}
    for c in series:
        slip[c] = a.slip_bps / 1e4 if a.slip_bps is not None else bt.book_slippage(c, a.size)
    coins = list(series)
    days = (window[-1] - window[start]) / 86_400_000
    print(f"Test window: {bt.iso_day(window[start])} to {bt.iso_day(window[-1])} ({days:.0f} days, {a.interval} bars), "
          f"{len(coins)} coins, {a.leverage:g}x leverage")
    print("Slippage per side, " + (f"fixed {a.slip_bps} bps" if a.slip_bps is not None else f"${a.size:,.0f} order on "
          f"today's book") + ": " + ", ".join(f"{c} {slip[c] * 1e4:.1f} bps" for c in coins))
    print(f"Fees {bt.TAKER_FEE:.3%} per side; funding as actually paid each hour.\n")

    results, saved = {}, {}
    for name, rule in bt.RULES.items():
        per = {c: bt.simulate(series[c], rule(series[c], bpd), start, slip=slip[c], leverage=a.leverage)
               for c in coins}
        results[name] = (bt.portfolio(list(per.values())), per)
    rh_cost = config.rules()["fill_model_bps"]["CRYPTOCURRENCY"] / 1e4
    b = series["BTC"]
    btc_spot = [b["c"][i] / b["o"][start] * (1 - rh_cost) for i in range(start, len(b["c"]))]
    btc_perp = bt.simulate(b, bt.rule_hold_long(b, bpd), start, slip=slip["BTC"])

    head = (f"{'strategy':36s} {'return':>8s} {'max drop':>9s} {'trades':>7s} {'wins':>5s} {'fees':>7s} "
            f"{'funding':>8s} {'slippage':>8s} {'in mkt':>6s}   return by thirds")
    print(head)

    def row(label, r, n_trades=None):
        c = r["curve"]
        tr = r.get("trades") or []
        wins = f"{sum(1 for x in tr if x > 0) / len(tr):5.0%}" if tr else "    -"
        th = "  ".join(f"{x:+6.1%}" for x in bt.thirds(c))
        liq = f"  ({r['liquidated']} liquidated)" if r.get("liquidated") else ""
        print(f"{label:36s} {c[-1] / c[0] - 1 if c[0] else -1:+8.1%} {bt.max_drawdown(c):9.1%} "
              f"{n_trades if n_trades is not None else len(tr):7d} {wins} {-r.get('fees', 0):+7.1%} "
              f"{-r.get('funding', 0):+8.1%} {-r.get('slippage', 0):+8.1%} {r.get('exposure', 1):6.0%}   {th}{liq}")
        return {"return": c[-1] / c[0] - 1 if c[0] else -1, "max_drawdown": bt.max_drawdown(c), "trades": len(tr),
                "fees": r.get("fees", 0), "funding": r.get("funding", 0), "slippage": r.get("slippage", 0),
                "exposure": r.get("exposure", 1), "thirds": bt.thirds(c)}

    for name, (pf, _) in results.items():
        saved[name] = row(name, pf)
    print("-" * len(head))
    saved["BTC buy and hold (spot, Robinhood cost)"] = row("BTC buy and hold (spot, Robinhood cost)",
                                                           {"curve": btc_spot, "fees": rh_cost}, 1)
    saved["BTC long perp held (1x)"] = row("BTC long perp held (1x)", btc_perp)
    print("\nCosts are shown as a share of the starting account (negative = paid, positive = received).")

    if a.by_coin:
        for name, (_, per) in results.items():
            print(f"\n{name}")
            for c, r in per.items():
                row(f"  {c}", r)

    rules = [n for n in results if n != "hold long perp"]
    best = max(rules, key=lambda n: saved[n]["return"])
    btc_hold, basket = saved["BTC buy and hold (spot, Robinhood cost)"]["return"], saved["hold long perp"]["return"]
    print(f"\nBest rule: {best} ({saved[best]['return']:+.1%}); buying Bitcoin and holding: {btc_hold:+.1%}; "
          f"holding these same coins: {basket:+.1%}.")
    print(f"Rules that beat buying Bitcoin and holding: {', '.join(n for n in rules if saved[n]['return'] > btc_hold) or 'none'}.")
    print(f"Rules that beat simply holding the same coins: "
          f"{', '.join(n for n in rules if saved[n]['return'] > basket) or 'none'}. "
          f"(If a rule only beats Bitcoin, the coin choice did the work, not the rule.)")
    wins_by_third = {n: sum(1 for x in saved[n]['thirds'] if x > 0) for n in rules}
    steady = [n for n, k in wins_by_third.items() if k == 3]
    print(f"Rules that made money in all three thirds: {', '.join(steady) or 'none'} "
          f"(one good stretch can carry a total; this checks it didn't).")

    if a.json:
        out = config.data_dir() / "backtests"
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"hl_{a.interval}_{bt.iso_day(window[-1])}_{'-'.join(coins)[:60]}.json"
        path.write_text(json.dumps({"coins": coins, "interval": a.interval, "start": bt.iso_day(window[start]),
                                    "end": bt.iso_day(window[-1]), "leverage": a.leverage,
                                    "slippage_bps": {c: slip[c] * 1e4 for c in coins}, "results": saved}, indent=2))
        print(f"Saved {path}")


if __name__ == "__main__":
    main()
