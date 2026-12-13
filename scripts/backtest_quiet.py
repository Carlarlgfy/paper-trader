#!/usr/bin/env python3
"""Backtest: quiet coins (haven't pumped) vs. chasing pumps vs. the bot's current momentum style, on every Robinhood coin.

Usage:  .venv/bin/python scripts/backtest_quiet.py [--days 1100] [--hold 10] [--refresh] [--set squeeze_max=1.0 ...]

Data: Coinbase daily candles, about 3 years per coin, cached in data/history/ for a day.
Every signal is computed from data up to that day's close only; the trade is bought at that close and judged with the
bot's own holding geometry (horizons.ladder: target 1.5x the stop, stop capped at 25%), after round-trip costs.

Two views:
  1. Signal study: every coin-day in each group (all days, quiet, chasing a pump, uptrend), with hit/stop rates and
     expected value per trade, split into three calendar periods so one lucky stretch can't carry the result.
  2. Portfolio replay: at most 3 positions of a third of the account each, one new buy per day, each held until its
     target, stop or 10 days. Compared with buying Bitcoin and holding.
Caveat: only coins Robinhood lists TODAY are tested (survivorship), which flatters every strategy about equally.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trader import config, marketdata, quiet, setups  # noqa: E402

CACHE = config.data_dir() / "history"
SLOTS = 3


def fetch(sym: str, days: int, refresh: bool) -> list[dict]:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{sym}.json"
    if path.exists() and not refresh and time.time() - path.stat().st_mtime < 86400:
        return json.loads(path.read_text())
    rows: dict[int, list] = {}
    end = datetime.now(timezone.utc)
    start_limit = end - timedelta(days=days)
    while end > start_limit:
        start = max(end - timedelta(days=299), start_limit)
        url = (f"https://api.exchange.coinbase.com/products/{sym}/candles?granularity=86400"
               f"&start={start.strftime('%Y-%m-%dT%H:%M:%SZ')}&end={end.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        try:
            raw = marketdata.http_json(url, headers=marketdata.UA)
        except Exception:
            raw = []
        if not raw:
            break
        for r in raw:
            rows[r[0]] = r
        end = start
        time.sleep(0.25)
    bars = [{"t": datetime.fromtimestamp(r[0], timezone.utc).date().isoformat(), "o": r[3], "h": r[2], "l": r[1],
             "c": r[4], "v": r[5]} for _, r in sorted(rows.items())]
    path.write_text(json.dumps(bars))
    return bars


def scanner_score(s: dict, i: int) -> float:
    """The live scanner's momentum score from daily closes: 24h change + a quarter of the 7-day change (in %)."""
    c = s["c"]
    return (c[i] / c[i - 1] - 1) * 100 + 0.25 * (c[i] / c[i - 7] - 1) * 100


def state(s: dict, i: int) -> str:
    return setups._state(s["c"], s["e20"], s["e50"], i)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=1100)
    ap.add_argument("--hold", type=int, default=quiet.HOLD_DAYS)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="try a different quiet_coins threshold, e.g. --set squeeze_max=1.0")
    a = ap.parse_args()
    hold, p = a.hold, dict(quiet.params())
    for kv in a.set:
        k, v = kv.split("=", 1)
        p[k] = float(v)
    cost = config.rules()["fill_model_bps"]["CRYPTOCURRENCY"] / 10_000

    data, missing = {}, []
    for sym in quiet.coins():
        b = fetch(sym, a.days, a.refresh)
        if len(b) < 240:
            missing.append(sym)
            continue
        s = quiet.series(b)
        _, s["e20"], s["e50"], _ = setups._series(b)
        s["t"] = [x["t"] for x in b]
        data[sym] = s
    print(f"Coins with 240+ days of Coinbase history: {len(data)} of {len(quiet.coins())}")
    print(f"Not testable here (too new or not on Coinbase): {', '.join(missing) or 'none'}")
    first = min(s["t"][180] for s in data.values())
    last = max(s["t"][-1] for s in data.values())
    print(f"Signal days: {first} to {last}; hold {hold} days; round-trip cost {2 * cost:.2%}\n")

    # 1. signal study ------------------------------------------------------------------------------------------------
    all_dates = sorted({t for s in data.values() for t in s["t"][180:]})
    cut1, cut2 = all_dates[len(all_dates) // 3], all_dates[2 * len(all_dates) // 3]
    period = lambda t: 0 if t < cut1 else 1 if t < cut2 else 2  # noqa: E731
    conds = ("ret20", "ret60", "squeeze", "vol_ratio", "rsi")
    groups: dict[str, list] = {k: [] for k in ("all days", "quiet", "chasing (anti-chase blocks)", "uptrend (bot's momentum state)",
                                               "uptrend, not chasing")}
    ablate: dict[str, list] = {c: [] for c in conds}
    fwd: dict[str, list] = {k: [] for k in groups}
    signals: dict[str, list] = {}   # date -> candidates for the portfolio replay
    for sym, s in data.items():
        for i in range(180, len(s["c"]) - 1):
            f = quiet.features_at(s, i)
            if not f or f["rsi"] is None:
                continue
            q, ch, up = quiet.is_quiet(f, p), quiet.chase(f, p), state(s, i) == "up"
            t = s["t"][i]
            signals.setdefault(t, []).append({"sym": sym, "i": i, "quiet": q, "chase": bool(ch), "up": up,
                                              "qscore": quiet.score(f), "mscore": scanner_score(s, i)})
            o = quiet.outcome(s, i, hold)
            if not o:
                continue
            o["period"] = period(t)
            r10 = s["c"][i + hold] / s["c"][i] - 1
            tags = ["all days"] + (["quiet"] if q else []) + (["chasing (anti-chase blocks)"] if ch else []) \
                + (["uptrend (bot's momentum state)"] if up else []) + (["uptrend, not chasing"] if up and not ch else [])
            for g in tags:
                groups[g].append(o)
                fwd[g].append(r10)
            for c in conds:   # quiet with one condition dropped: which conditions matter?
                loose = dict(p)
                if c == "ret20":
                    loose.update(ret20_min=-9, ret20_max=9)
                elif c == "ret60":
                    loose.update(ret60_max=99)
                elif c == "squeeze":
                    loose.update(squeeze_max=1.0)
                elif c == "vol_ratio":
                    loose.update(vol_ratio_min=0)
                else:
                    loose.update(rsi_min=0, rsi_max=100)
                if quiet.is_quiet(f, loose):
                    ablate[c].append(o)

    def line(name, outs, r10=None):
        sm = quiet.summarize(outs, cost, hold)
        if not sm["samples"]:
            return f"{name:34s}      0"
        per = [quiet.summarize([o for o in outs if o["period"] == k], cost, hold) for k in range(3)]
        med = f"{statistics.median(r10) * 100:+6.1f}%" if r10 else "   -  "
        return (f"{name:34s} {sm['samples']:6d}  {sm['p_target']:5.0%}  {sm['p_stop']:5.0%}  {sm['ev_pct']:+6.2f}%  "
                f"{sm['win_rate']:5.0%}  {med}   " + "  ".join(f"{x.get('ev_pct', 0):+6.2f}%" for x in per))
    print("1) Every coin-day, by group (EV = average result per trade after costs, using the bot's target/stop)")
    print(f"{'group':34s} {'trades':>6s}  {'target':>5s}  {'stop':>5s}  {'EV':>7s}  {'wins':>5s}  {'median10d':>7s}   "
          f"EV by period: {first}..{cut1} | ..{cut2} | ..{last}")
    for g, outs in groups.items():
        print(line(g, outs, fwd[g]))
    print("\n   Quiet with one condition removed (if EV barely changes, that condition isn't doing much):")
    for c, outs in ablate.items():
        print(line(f"   without {c}", outs))

    # 2. portfolio replay ----------------------------------------------------------------------------------------------
    def replay(pick, label):
        equity, cash, open_, trades, curve = 1.0, 1.0, [], [], []
        for t in all_dates:
            still = []
            for pos in open_:   # exits first
                s = data[pos["sym"]]
                if pos["exit_i"] is not None and s["t"][pos["exit_i"]] <= t:
                    cash += pos["stake"] * (1 + pos["ret"] - 2 * cost)
                    trades.append(pos["ret"] - 2 * cost)
                else:
                    still.append(pos)
            open_ = still
            held = {x["sym"] for x in open_}
            cands = [c for c in signals.get(t, []) if c["sym"] not in held]
            choice = pick(cands) if len(open_) < SLOTS else None
            equity = cash + sum(x["stake"] * data[x["sym"]]["c"][idx[x["sym"]].get(t, x["i"])] / data[x["sym"]]["c"][x["i"]]
                                for x in open_)
            if choice:
                s = data[choice["sym"]]
                o = quiet.outcome(s, choice["i"], hold)
                if o:
                    stake = min(cash, equity / SLOTS)
                    cash -= stake
                    open_.append({"sym": choice["sym"], "i": choice["i"], "stake": stake, "ret": o["ret"],
                                  "exit_i": choice["i"] + o["days"]})
            curve.append(equity)
        peak, dd = 0.0, 0.0
        for v in curve:
            peak = max(peak, v)
            dd = min(dd, v / peak - 1)
        wins = sum(1 for x in trades if x > 0)
        return (f"{label:40s} {curve[-1] - 1:+8.1%}  {dd:8.1%}  {len(trades):6d}  "
                f"{(wins / len(trades)) if trades else 0:5.0%}  {statistics.mean(trades) * 100 if trades else 0:+6.2f}%")

    idx = {sym: {t: i for i, t in enumerate(s["t"])} for sym, s in data.items()}
    rng = random.Random(7)
    print(f"\n2) Portfolio replay, {all_dates[0]} to {all_dates[-1]} (3 slots, 1 buy a day, same exits for all)")
    print(f"{'strategy':40s} {'return':>8s}  {'max drop':>8s}  {'trades':>6s}  {'wins':>5s}  {'avg trade':>8s}")
    print(replay(lambda cs: max((c for c in cs if c["quiet"]), key=lambda c: c["qscore"], default=None),
                 "quiet coins (new)"))
    print(replay(lambda cs: max(cs, key=lambda c: c["mscore"], default=None),
                 "top mover (like the scanner)"))
    print(replay(lambda cs: max((c for c in cs if c["up"]), key=lambda c: c["mscore"], default=None),
                 "top mover in an uptrend (like today)"))
    print(replay(lambda cs: max((c for c in cs if c["up"] and not c["chase"]), key=lambda c: c["mscore"], default=None),
                 "top mover in an uptrend + anti-chase"))
    rand = [replay(lambda cs: rng.choice(cs) if cs else None, f"random coin (run {k + 1})") for k in range(3)]
    print("\n".join(rand))
    btc = data.get("BTC-USD")
    if btc:
        i0 = btc["t"].index(all_dates[0]) if all_dates[0] in btc["t"] else 180
        print(f"{'buy Bitcoin and hold':40s} {btc['c'][-1] / btc['c'][i0] - 1:+8.1%}")


if __name__ == "__main__":
    main()
