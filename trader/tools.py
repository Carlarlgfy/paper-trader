"""Registry of the analysis tools the cycle runs. Each can be switched on/off in Pro -> Settings.

To add a tool: write a pure function (like ta.analyze or context.market_context), register it here, and call it in
pipeline.run_cycle behind `tools.enabled("<name>")`, putting its compact output into `features[symbol]` or the
strategist's input. See EXTENDING.md.
"""
from __future__ import annotations

from . import config

TOOLS = {
    "technicals": {"label": "Technical indicators and 5 strategy signals (RSI, MACD, ADX, Bollinger, Donchian...)",
                   "default": True},
    "odds": {"label": "Measured odds and expected value per trade (spot vs futures vs options)", "default": True},
    "market_context": {"label": "Market backdrop: Fear & Greed, funding rates, prediction-market odds, trending coins",
                       "default": True},
    "chart_vision": {"label": "Draw charts and let the vision model read them (adds ~2 minutes per cycle)",
                     "default": True},
}


def enabled(name: str) -> bool:
    return bool((config.cfg().get("tools") or {}).get(name, TOOLS[name]["default"]))


def state() -> list[dict]:
    return [{"name": k, "label": v["label"], "enabled": enabled(k)} for k, v in TOOLS.items()]
