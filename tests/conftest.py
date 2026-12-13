import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from trader import config, db

FIXTURE = Path(__file__).parent / "fixtures" / "v1_fixture.sqlite3"


class Clock:
    def __init__(self, value: datetime):
        self.value = value

    def set(self, y, m, d, hh, mm):
        self.value = datetime(y, m, d, hh, mm, tzinfo=timezone.utc)

    def __call__(self):
        return self.value


@pytest.fixture
def clock(monkeypatch):
    c = Clock(datetime(2026, 9, 24, 14, 0, tzinfo=timezone.utc))  # Thu 10:00 ET, market open
    monkeypatch.setattr(config, "now_utc", c)
    return c


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    """Every test gets its own empty data folder, so no test can read or change the real database."""
    monkeypatch.setattr(config, "_data_dir", tmp_path)
    return tmp_path


@pytest.fixture
def fresh_db(data_dir, clock):
    db.init_db()
    return data_dir


@pytest.fixture
def legacy_db(data_dir, clock):
    shutil.copy(FIXTURE, data_dir / "paper_trader.sqlite3")
    config.save_cfg({**config.DEFAULTS, "starting_capital": 100.0, "monthly_goal": 110.0,
                     "risk_profile": "aggressive", "max_trades_per_day": 4})
    return data_dir


def quote(symbol, price, clock, kind=None, exch="NMS", trend="up"):
    return {"symbol": symbol, "price": price, "quote_ts": clock().isoformat(),
            "instrument_type": kind or ("ETF" if symbol in ("SPY", "QQQ") else "EQUITY"),
            "exchange": "PCX" if symbol in ("SPY", "QQQ") else exch, "name": symbol,
            "metrics": {"trend": trend, "sma10": 1, "sma20": 1}}
