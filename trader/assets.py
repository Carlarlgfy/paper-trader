"""Asset classes for the portfolio builder: stocks, bonds (bond ETFs), crypto and cash."""
from __future__ import annotations

from . import config

CLASSES = ("stocks", "bonds", "crypto", "options", "futures", "perps", "predictions", "cash")
LABELS = {"stocks": "Stocks", "bonds": "Bonds", "crypto": "Crypto", "options": "Options", "futures": "Futures (open P/L)",
          "perps": "Hyperliquid perps (open P/L)", "predictions": "Predictions", "cash": "Cash"}


def is_crypto(symbol: str, instrument_type: str | None = None) -> bool:
    return instrument_type == "CRYPTOCURRENCY" or symbol.upper().endswith(config.rules()["crypto"]["yahoo_suffix"])


def asset_class(symbol: str, instrument_type: str | None = None) -> str:
    if symbol.startswith("PM:") or instrument_type == "PREDICTION":
        return "predictions"
    if symbol.startswith("/") or instrument_type == "FUTURE":
        return "futures"
    if symbol.startswith("HL:") or instrument_type == "PERP":
        return "perps"
    if " " in symbol or instrument_type == "OPTION":
        return "options"
    if is_crypto(symbol, instrument_type):
        return "crypto"
    if symbol.upper() in config.rules()["bond_etfs"]:
        return "bonds"
    return "stocks"


def normalize(symbol: str, asset: str | None = None) -> str:
    """BTC -> BTC-USD when entered as crypto (Yahoo's symbol for the USD price)."""
    s = symbol.strip().upper()
    suffix = config.rules()["crypto"]["yahoo_suffix"]
    if asset == "crypto" and not s.endswith(suffix):
        s += suffix
    return s


def allocation(cash: float, positions: list[dict], types: dict[str, str | None]) -> dict:
    """Dollar value and share of equity per asset class."""
    values = {c: 0.0 for c in CLASSES}
    values["cash"] = cash
    for p in positions:
        values[asset_class(p["symbol"], types.get(p["symbol"]))] += p["value"]
    total = sum(values.values()) or 1.0
    return {c: {"label": LABELS[c], "value": values[c], "pct": values[c] / total} for c in CLASSES}


def leverage(symbol: str) -> float:
    """Daily leverage multiple for leveraged/inverse ETFs (e.g. 3 for TQQQ, -3 for SQQQ); 1 otherwise."""
    return float(config.rules().get("leveraged_etfs", {}).get(symbol.upper(), 1))
