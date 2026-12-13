"""Non-technical market context: crypto Fear & Greed, derivatives funding/open interest (OKX public data),
CoinGecko trending searches. Every source is optional; failures are reported as unavailable, never guessed."""
from __future__ import annotations

import math
import re
import threading
import time

from . import marketdata

_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()


def _cached(key: str, ttl: int, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def fear_greed() -> dict:
    def f():
        d = marketdata.http_json("https://api.alternative.me/fng/?limit=8", headers=marketdata.UA)["data"]
        return {"value": int(d[0]["value"]), "label": d[0]["value_classification"],
                "week_ago": int(d[-1]["value"]), "source": "alternative.me Crypto Fear & Greed"}
    return _cached("fng", 3600, f)


def funding(base: str) -> dict | None:
    """Perpetual-swap funding rate and open interest for a coin (OKX public data). Positive funding = longs pay
    shorts (crowded longs); strongly negative = crowded shorts."""
    def f():
        for inst in (f"{base}-USDT-SWAP", f"{base}-USD-SWAP"):
            try:
                fr = marketdata.http_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst}",
                                          headers=marketdata.UA)["data"]
                oi = marketdata.http_json(f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={inst}",
                                          headers=marketdata.UA)["data"]
                if fr:
                    rate = float(fr[0]["fundingRate"])
                    return {"funding_rate_8h_pct": round(rate * 100, 4), "annualized_pct": round(rate * 3 * 365 * 100, 1),
                            "open_interest_usd": float(oi[0]["oiUsd"]) if oi else None, "instrument": inst,
                            "crowding": "longs crowded" if rate > 0.0003 else "shorts crowded" if rate < -0.0001 else "neutral"}
            except Exception:
                continue
        return None
    return _cached(f"fund:{base}", 900, f)


def trending() -> list[str]:
    def f():
        d = marketdata.http_json("https://api.coingecko.com/api/v3/search/trending", headers=marketdata.UA)
        return [c["item"]["symbol"].upper() for c in d.get("coins", [])]
    return _cached("trending", 900, f)


def market_context(crypto_bases: list[str]) -> dict:
    out: dict = {"unavailable": []}
    for name, fn in (("fear_greed", fear_greed), ("trending_on_coingecko", trending)):
        try:
            out[name] = fn()
        except Exception as exc:
            out["unavailable"].append(f"{name}: {str(exc)[:80]}")
    try:
        out["prediction_market_odds"] = prediction_odds(crypto_bases)
    except Exception as exc:
        out["unavailable"].append(f"prediction markets: {str(exc)[:80]}")
    out["funding"] = {}
    for b in crypto_bases[:8]:
        try:
            f = funding(b)
            if f:
                out["funding"][b] = f
        except Exception:
            pass
    return out


MACRO_WORDS = ("fed ", "federal reserve", "interest rate", "rate cut", "rate hike", "cpi", "inflation", "recession",
               "gdp", "unemployment", "jobs report", "payroll", "s&p", "nasdaq", "dow", "tariff")
POLITICS_WORDS = ("governor", "senate", "senator", "election", "mayor", "democratic", "republican", "congress",
                  "nominee", "primary")
COIN_NAMES = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "XRP": "xrp", "DOGE": "dogecoin", "ADA": "cardano"}


def prediction_odds(bases: list[str], limit: int = 10) -> list[dict]:
    """Crowd-implied probabilities from prediction markets that bear on the macro backdrop or the coins in play."""
    from . import predictions
    # Whole words only: short tickers like "RAY" or "DOW" must not match inside unrelated words ("party", "window").
    words = list(MACRO_WORDS) + [COIN_NAMES.get(b, b.lower()) for b in bases if len(b) >= 3 or b in COIN_NAMES] + ["crypto"]
    pattern = re.compile(r"\b(" + "|".join(re.escape(w.strip()) for w in words) + r")\b")
    out = []
    for m in predictions.markets(None, 400):
        text = f"{m['title']} {m['choice']}".lower()
        if any(w in text for w in POLITICS_WORDS):
            continue
        if pattern.search(text) and m["yes_bid"] is not None and m["yes_ask"]:
            vol = max(m["volume_24h"], 0.0)
            # Heavily traded markets aggregate more informed money: reliability grows with volume.
            reliability = round(min(0.9, max(0.2, 0.2 + 0.14 * math.log10(vol + 1))), 2)
            out.append({"question": m["title"] + (f" - {m['choice']}" if m["choice"] else ""),
                        "implied_probability": round((m["yes_bid"] + m["yes_ask"]) / 2, 2),
                        "reliability": reliability, "spread": round(m["yes_ask"] - m["yes_bid"], 2),
                        "closes": m["close_time"], "volume_24h": round(vol)})
    return sorted(out, key=lambda r: -r["volume_24h"])[:limit]
