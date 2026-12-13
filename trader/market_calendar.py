"""NYSE trading calendar: holidays, early closes, sessions and trading-day math.

Rules are computed rather than hardcoded so they keep working in future years.
tests/test_calendar.py cross-checks them against the exchange_calendars
library when it is installed.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache

from . import config

OPEN = time(9, 30)
CLOSE = time(16, 0)
EARLY_CLOSE = time(13, 0)

# Unscheduled full-day closures (national days of mourning, weather).
AD_HOC_CLOSURES = {
    date(2012, 10, 29), date(2012, 10, 30),  # Hurricane Sandy
    date(2018, 12, 5),                       # President G.H.W. Bush
    date(2025, 1, 9),                        # President Carter
}


def _easter(year: int) -> date:
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _extra(kind: str) -> set[date]:
    try:
        return {date.fromisoformat(x) for x in config.rules().get(kind, [])}
    except Exception:
        return set()


@lru_cache(maxsize=64)
def holidays(year: int) -> frozenset[date]:
    days = set()
    new_year = date(year, 1, 1)
    if new_year.weekday() == 6:
        days.add(new_year + timedelta(days=1))
    elif new_year.weekday() != 5:  # NYSE does not observe a Saturday New Year on Friday
        days.add(new_year)
    days.add(_nth_weekday(year, 1, 0, 3))    # Martin Luther King Jr. Day
    days.add(_nth_weekday(year, 2, 0, 3))    # Washington's Birthday
    days.add(_easter(year) - timedelta(days=2))  # Good Friday
    days.add(_last_weekday(year, 5, 0))      # Memorial Day
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))  # Juneteenth
    days.add(_observed(date(year, 7, 4)))    # Independence Day
    days.add(_nth_weekday(year, 9, 0, 1))    # Labor Day
    days.add(_nth_weekday(year, 11, 3, 4))   # Thanksgiving
    days.add(_observed(date(year, 12, 25)))  # Christmas
    days |= {d for d in AD_HOC_CLOSURES if d.year == year}
    return frozenset(days)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year) and d not in _extra("extra_closures")


@lru_cache(maxsize=64)
def early_closes(year: int) -> frozenset[date]:
    days = set()
    july3 = date(year, 7, 3)
    if july3.weekday() <= 3:  # July 4th falls Tuesday-Friday
        days.add(july3)
    days.add(_nth_weekday(year, 11, 3, 4) + timedelta(days=1))  # day after Thanksgiving
    xmas_eve = date(year, 12, 24)
    if xmas_eve.weekday() <= 3:
        days.add(xmas_eve)
    return frozenset(d for d in days if is_trading_day(d))


def close_time(d: date) -> time:
    if d in early_closes(d.year) or d in _extra("extra_early_closes"):
        return EARLY_CLOSE
    return CLOSE


def session(d: date) -> tuple[datetime, datetime] | None:
    """Regular session open/close for a date as ET-aware datetimes, or None."""
    if not is_trading_day(d):
        return None
    return (datetime.combine(d, OPEN, config.ET), datetime.combine(d, close_time(d), config.ET))


def market_date(ts: datetime | None = None) -> date:
    return (ts or config.now_utc()).astimezone(config.ET).date()


def is_open(ts: datetime | None = None) -> bool:
    ts = ts or config.now_utc()
    bounds = session(market_date(ts))
    return bool(bounds and bounds[0] <= ts < bounds[1])


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def previous_trading_day(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def add_trading_days(d: date, n: int) -> date:
    for _ in range(n):
        d = next_trading_day(d)
    return d


def trading_days(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if is_trading_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def next_open(ts: datetime | None = None) -> datetime:
    ts = ts or config.now_utc()
    d = market_date(ts)
    bounds = session(d)
    if bounds and ts < bounds[0]:
        return bounds[0]
    return session(next_trading_day(d))[0]


def remaining_trading_days(target: date, ts: datetime | None = None) -> int:
    """Trading days left until target (inclusive), counting today only if its session hasn't closed."""
    ts = ts or config.now_utc()
    today = market_date(ts)
    days = trading_days(today, target)
    bounds = session(today)
    if days and days[0] == today and bounds and ts >= bounds[1]:
        days = days[1:]
    return len(days)


def status(ts: datetime | None = None) -> dict:
    ts = ts or config.now_utc()
    d = market_date(ts)
    bounds = session(d)
    return {
        "open": is_open(ts),
        "market_date": d.isoformat(),
        "trading_day": bounds is not None,
        "session_open": bounds[0].isoformat() if bounds else None,
        "session_close": bounds[1].isoformat() if bounds else None,
        "early_close": bool(bounds and bounds[1].time() == EARLY_CLOSE),
        "next_open": next_open(ts).isoformat(),
    }
