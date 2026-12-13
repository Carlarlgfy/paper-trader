#!/usr/bin/env python3
"""Does buzz come before price moves? Test the logged Buzz reports against what prices did next.

Usage on the Brain:  ./venv/bin/python scripts/buzz_check.py [--days 3]

For every logged report old enough, each coin's price then is compared with its price in the report closest to
--days later. Coins are split by Buzz score and by rising buzz (vs. usual), and the average later move of the top
group is compared with everyone else, minus Bitcoin's move over the same span (so a market-wide rally doesn't count).
Reports overlap (one every 2 hours), so wait for a few weeks of data before trusting a difference: the script says
how many separate days it rests on.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trader import db  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=3.0, help="how far ahead to measure the move")
    a = ap.parse_args()
    with db.session() as con:
        reps = [json.loads(r["report_json"]) for r in con.execute("SELECT report_json FROM buzz_reports ORDER BY id")]
    if len(reps) < 2:
        print("Not enough Buzz reports yet.")
        return
    at = [datetime.fromisoformat(r["created_at"]) for r in reps]
    groups = {"top 10 by Buzz": [], "the rest": [], "buzz rising most (top 10)": [], "buzz not rising": []}
    days = set()
    for i, r in enumerate(reps):
        target = at[i].timestamp() + a.days * 86400
        j = min(range(len(reps)), key=lambda k: abs(at[k].timestamp() - target))
        if abs(at[j].timestamp() - target) > 6 * 3600 or j <= i:
            continue
        later = {c["symbol"]: c.get("price") for c in reps[j]["coins"]}
        moves = {c["symbol"]: later[c["symbol"]] / c["price"] - 1 for c in r["coins"]
                 if c.get("price") and later.get(c["symbol"])}
        btc = moves.get("BTC-USD", 0.0)
        coins = [c for c in r["coins"] if c["symbol"] in moves and c["symbol"] != "BTC-USD" and c.get("buzz") is not None]
        if len(coins) < 20:
            continue
        days.add(at[i].date())
        by_buzz = sorted(coins, key=lambda c: -c["buzz"])
        for k, c in enumerate(by_buzz):
            groups["top 10 by Buzz" if k < 10 else "the rest"].append(moves[c["symbol"]] - btc)
        rising = sorted((c for c in coins if c.get("buzz_change") is not None), key=lambda c: -c["buzz_change"])
        for k, c in enumerate(rising):
            groups["buzz rising most (top 10)" if k < 10 else "buzz not rising"].append(moves[c["symbol"]] - btc)
    if not days:
        print(f"No report has a match {a.days:g} days later yet. Check back once the log is that old.")
        return
    print(f"Moves over the next {a.days:g} days versus Bitcoin, from reports on {len(days)} separate days "
          f"({min(days)} to {max(days)}):")
    for name, xs in groups.items():
        if xs:
            print(f"  {name:28s} {len(xs):6d} samples   average {statistics.mean(xs) * 100:+6.2f}%   "
                  f"median {statistics.median(xs) * 100:+6.2f}%   beat Bitcoin {sum(1 for x in xs if x > 0) / len(xs):5.0%}")
    if len(days) < 21:
        print(f"\nOnly {len(days)} days so far: differences this early are mostly noise. Aim for at least 3 weeks.")


if __name__ == "__main__":
    main()
