from datetime import date, datetime, timezone

import pytest

from trader import market_calendar as mc


def utc(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)


def test_known_2026_dates():
    assert not mc.is_trading_day(date(2026, 11, 26))  # Thanksgiving
    assert mc.close_time(date(2026, 11, 27)).hour == 13  # day after Thanksgiving
    assert not mc.is_trading_day(date(2026, 12, 25))
    assert mc.close_time(date(2026, 12, 24)).hour == 13
    assert not mc.is_trading_day(date(2026, 7, 3))  # July 4th on Saturday, observed Friday
    assert not mc.is_trading_day(date(2026, 4, 3))  # Good Friday
    assert mc.is_trading_day(date(2026, 9, 24))


def test_open_uses_eastern_time():
    assert mc.is_open(utc(2026, 9, 24, 13, 30))       # 9:30 ET
    assert not mc.is_open(utc(2026, 9, 24, 13, 29))
    assert not mc.is_open(utc(2026, 9, 24, 20, 0))    # 16:00 ET
    assert not mc.is_open(utc(2026, 11, 27, 18, 30))  # 13:30 ET on early close


def test_settlement_skips_weekend_and_holiday():
    assert mc.add_trading_days(date(2026, 9, 25), 1) == date(2026, 9, 28)
    assert mc.add_trading_days(date(2026, 11, 25), 1) == date(2026, 11, 27)


def test_remaining_trading_days_excludes_today_after_close():
    before = utc(2026, 10, 26, 14, 0)
    after = utc(2026, 10, 26, 21, 0)
    assert mc.remaining_trading_days(date(2026, 10, 30), before) == 5
    assert mc.remaining_trading_days(date(2026, 10, 30), after) == 4


def test_matches_exchange_calendars():
    xc = pytest.importorskip("exchange_calendars")
    cal = xc.get_calendar("XNYS", start="2016-01-01", end="2030-12-31")
    sessions = {s.date() for s in cal.sessions}
    ours = set(mc.trading_days(date(2016, 1, 1), date(2030, 12, 31)))
    assert ours == sessions, sorted(ours ^ sessions)[:10]
    theirs_early = {s.date() for s in cal.early_closes}
    ours_early = {d for d in ours if mc.close_time(d).hour == 13}
    assert ours_early == theirs_early, sorted(ours_early ^ theirs_early)


def test_restart_remembers_the_last_cycle(fresh_db, clock):
    from trader import db, pipeline, scheduler
    with db.session() as con:
        con.execute("INSERT INTO cycles(id,started_at,finished_at,status) VALUES('a',?,?,'OK')",
                    ("2026-09-24T13:50:00+00:00", "2026-09-24T13:57:00+00:00"))
    pipeline.STATE["last_cycle_at"] = pipeline.STATE["last_cycle_started_at"] = None
    scheduler.recover_interrupted()
    assert pipeline.state()["last_cycle_at"] == "2026-09-24T13:57:00+00:00"
    assert pipeline.state()["last_cycle_started_at"] == "2026-09-24T13:50:00+00:00"     # interval is start-to-start


def test_cycle_waits_for_the_model_server(fresh_db, monkeypatch):
    import asyncio
    from trader import config, llm, pipeline, scheduler
    ran = []
    monkeypatch.setattr(pipeline, "run_cycle", lambda trigger: ran.append(trigger))
    monkeypatch.setattr(scheduler, "cycle_allowed", lambda now: True)
    monkeypatch.setattr(llm, "ready", lambda: False)
    config.save_cfg({**config.DEFAULTS, "enabled": True})
    pipeline.STATE["last_cycle_started_at"] = None

    async def one_tick():
        task = asyncio.create_task(scheduler.cycle_loop())
        await asyncio.sleep(0.2)
        task.cancel()
    asyncio.run(one_tick())
    assert ran == []                                      # Ollama down: no cycle, no failure
    monkeypatch.setattr(llm, "ready", lambda: True)
    asyncio.run(one_tick())
    assert ran == ["scheduled"]
