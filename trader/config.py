"""Paths, configuration files, clock and the Robinhood rules file."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
RULES_PATH = ROOT / "rules" / "robinhood_2026-09.json"
ET = ZoneInfo("America/New_York")

_data_dir = Path(os.environ.get("PAPER_TRADER_DATA", ROOT / "data"))

DEFAULT_MODELS = {
    "extractor": "qwen3.5:9b",
    "analyst": "gpt-oss:20b",
    "critic": "gpt-oss:20b",  # won the 2026-09-24 critic bake-off (11/11)
    "coach": "qwen3.5:9b",
}

DEFAULTS: dict = {
    "watchlist": ["SPY", "QQQ", "AAPL", "MSFT", "NVDA"],
    "cycle_minutes": 30,
    "enabled": False,
    "data_provider": "yahoo",
    "models": DEFAULT_MODELS,
    "ollama_url": "http://127.0.0.1:11434/api/chat",
    "ntfy_url": "",
    "sec_contact": "",
    "daily_lesson": True,
    "daily_trade_limit": 4,        # bot trades per day, buys and sells (stop-loss exits don't count); every strategy
    "crypto_report_minutes": 120,  # rebuild the Crypto Report (all coins) this often
    "buzz_minutes": 120,           # measure the Buzz table (chatter, trending, volume, futures) this often
    "daily_wrap_hour_et": 20,      # write the 24-hour Daily wrap at this hour, Eastern time
    # New Robinhood screenshots in the shared "Shared Images" folder become a portfolio automatically:
    "screenshot_auto": True,       # watch the folder
    "screenshot_autostart": True,  # start the new portfolio if nothing else is running
    "screenshot_goal_pct": 10,     # goal: this % gain...
    "screenshot_goal_days": 10,    # ...in this many days
}


def set_data_dir(path: Path | str) -> None:
    """Point all storage at another directory (used by tests)."""
    global _data_dir
    _data_dir = Path(path)


def data_dir() -> Path:
    _data_dir.mkdir(parents=True, exist_ok=True)
    return _data_dir


def db_path() -> Path:
    return data_dir() / "paper_trader.sqlite3"


def config_path() -> Path:
    return data_dir() / "config.json"


def secrets_path() -> Path:
    return data_dir() / "secrets.json"


def now_utc() -> datetime:
    """Single clock for the whole app so tests can freeze time."""
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().isoformat()


def read_json(path: Path, default: dict) -> dict:
    try:
        return {**default, **json.loads(path.read_text())}
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(default)


def write_json(path: Path, value: dict, secret: bool = False) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n")
    os.chmod(tmp, 0o600 if secret else 0o644)
    tmp.replace(path)


def cfg() -> dict:
    value = read_json(config_path(), DEFAULTS)
    value["models"] = {**DEFAULT_MODELS, **(value.get("models") or {})}
    return value


def save_cfg(value: dict) -> None:
    write_json(config_path(), value)


def secrets() -> dict:
    return read_json(secrets_path(), {})


_rules_cache: dict | None = None


def rules() -> dict:
    global _rules_cache
    if _rules_cache is None:
        _rules_cache = json.loads(RULES_PATH.read_text())
    return _rules_cache
