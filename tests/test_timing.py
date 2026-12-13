"""Job timing history and duration estimates."""
from fastapi.testclient import TestClient

from trader import crypto_report, timing, web
from tests.test_crypto_report import fake_market
from tests.test_pipeline_web import create, fakes  # noqa: F401  (fixture)


def test_no_history_gives_a_first_guess(fresh_db):
    e = timing.estimate("crypto_report_build")
    assert e["n"] == 0 and e["expected_s"] == timing.DEFAULT_SECONDS["crypto_report_build"]


def test_estimate_uses_similar_runs_and_scales_by_size(fresh_db):
    for s in (80, 90, 85, 88):                                   # normal builds: ~1 s per coin
        timing.record("crypto_report_build", s, {"coins": 86, "first_of_day": False})
    for s in (200, 210, 190):                                    # first build of the day downloads a year of bars
        timing.record("crypto_report_build", s, {"coins": 86, "first_of_day": True})
    first = timing.estimate("crypto_report_build", {"coins": 86, "first_of_day": True}, match=("first_of_day",), per="coins")
    later = timing.estimate("crypto_report_build", {"coins": 86, "first_of_day": False}, match=("first_of_day",), per="coins")
    assert 180 < first["expected_s"] < 220 and 78 < later["expected_s"] < 92 and first["n"] == 3 and later["n"] == 4
    half = timing.estimate("crypto_report_build", {"coins": 43, "first_of_day": False}, match=("first_of_day",), per="coins")
    assert abs(half["expected_s"] - later["expected_s"] / 2) < 1
    assert later["low_s"] <= later["median_s"] <= later["high_s"] <= later["max_s"]


def test_failed_runs_are_not_used(fresh_db):
    timing.record("asset_report", 40, {})
    timing.record("asset_report", 999, {}, ok=False)
    assert timing.estimate("asset_report")["max_s"] == 40


def test_time_left_uses_progress_and_never_hits_zero():
    assert timing.remaining(100, 50, done=50, total=100) == 50        # halfway at the expected pace
    assert timing.remaining(100, 20, done=10, total=100) > 80         # slower than expected: says so
    assert timing.remaining(100, 150) > 0                             # overran the estimate


def test_crypto_report_records_its_time_and_serves_an_estimate(fresh_db, clock, monkeypatch):
    fake_market(monkeypatch, clock)
    crypto_report.refresh(with_ai=False)
    h = timing.history("crypto_report_build")
    assert len(h) == 1 and h[0]["params"] == {"coins": 3, "first_of_day": True, "with_ai": False, "cycle_running": False}
    t = TestClient(web.app).get("/api/crypto-report").json()["timing"]
    assert t["building"] is False and t["next_at"] and t["estimate"]["expected_s"] > 0


def test_trading_cycle_is_timed_and_state_reports_time_left(fakes):  # noqa: F811
    from trader import pipeline
    client = TestClient(web.app)
    create(client)
    assert pipeline.run_cycle("manual")["status"] == "ok"
    h = timing.history("trading_cycle")
    assert len(h) == 1 and h[0]["ok"] and "market_open" in h[0]["params"]
    assert client.get("/api/state").json()["cycle_eta"] is None       # nothing running now
    assert client.get("/api/timings").json()["trading_cycle"]["estimate"]["n"] == 1


def test_runs_under_other_conditions_are_not_trusted(fresh_db):
    for sec in (3, 3, 4):
        timing.record("crypto_report_build", sec, {"coins": 86, "first_of_day": False})
    e = timing.estimate("crypto_report_build", {"coins": 86, "first_of_day": True}, match=("first_of_day",), per="coins")
    assert e["n"] == 0 and e["expected_s"] == timing.DEFAULT_SECONDS["crypto_report_build"]


def test_fast_per_unit_times_are_not_rounded_away(fresh_db):
    for sec in (3.0, 3.2, 2.9):                       # ~0.035 s per coin
        timing.record("crypto_report_build", sec, {"coins": 86, "first_of_day": False})
    e = timing.estimate("crypto_report_build", {"coins": 86, "first_of_day": False}, match=("first_of_day",), per="coins")
    assert 2.8 < e["expected_s"] < 3.3
