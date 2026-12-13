#!/usr/bin/env python3
"""Smoke test for Hyperliquid data: Hyperliquid's free public API, then one 0xArchive call if a key is set.

Usage on the Brain:  ./venv/bin/python scripts/hl_smoke.py [--coin BTC]

Without a key it checks the public API only and says how to add one. With a key it makes one cheap 0xArchive call
(order book, depth 1: about 1 credit) and prints success, the mid price and the credits left. It never prints the
key. To add the key, put it in data/secrets.json as {"oxarchive_api_key": "0xa_..."} and run chmod 600 on that
file, or export OXARCHIVE_API_KEY before running.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trader import config, hl_data  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--coin", default="BTC")
    coin = ap.parse_args().coin.upper()

    print("Hyperliquid public API (no account)")
    b = hl_data.book(coin)
    ctx = hl_data.perp_contexts().get(coin) or {}
    print(f"  {coin} bid {b['bid']}  ask {b['ask']}  spread {b['spread_bps']} bps  ({b['ts']})")
    if ctx:
        print(f"  funding {ctx['funding_hourly'] * 100:.5f}%/h  open interest {ctx['open_interest']:,.2f} {coin}  "
              f"24h volume ${ctx['day_volume_usd']:,.0f}  max leverage {ctx['max_leverage']}x")

    print("0xArchive")
    status = hl_data.key_status()
    print(f"  key: {status}")
    if status == "missing":
        print(f"  skipped: no key yet. Add it to {config.secrets_path()} (chmod 600) or export OXARCHIVE_API_KEY.")
        return 0
    try:
        data = hl_data.archive_book(coin, depth=1)
    except hl_data.ArchiveError as exc:
        print(f"  failed: {exc}")
        return 1
    u = hl_data.usage()
    print(f"  success  {coin} mid {data.get('mid_price')}  ({data.get('timestamp')})")
    print(f"  credits left this month: {u.get('remaining', 'unknown')} of {u.get('limit', 'unknown')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
