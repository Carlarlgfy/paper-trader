"""Automatic pipeline: pictures in the Brain's folder -> checked -> saved portfolio (started if nothing runs).
It must never guess: anything the checks can't confirm stops for review."""
import time

from fastapi.testclient import TestClient

from trader import config, db, image_import, llm, marketdata, pipeline, web
from tests.conftest import quote
from tests.test_image_import import png
from tests.test_pipeline_web import create, fakes  # noqa: F401  (fixture)

PRICES = {"HYPE-USD": 93.0, "LINK-USD": 13.4, "BND": 70.5, "SPY": 600.0, "MSFT": 500.0, "AAPL": 300.0}
GOOD = {"holdings": [{"symbol": "HYPE", "section": "crypto", "quantity": "4.3347", "shown_value": "$92.82"},
                     {"symbol": "LINK", "section": "crypto", "quantity": "22.8728", "shown_value": "$12.41"},
                     {"symbol": "BND", "section": "stocks", "quantity": "22.15 shares", "shown_value": "$70.79"}],
        # 4.3347*92.82 + 22.8728*12.41 + 22.15*70.79 + 0.04 = 2254.28 at the screenshot's own prices
        "total_value": "$2,254.28", "buying_power": "$0.04", "cash": ""}


def setup(monkeypatch, tmp_path, clock, reading=GOOD, fakes=None):
    monkeypatch.setattr(image_import, "FOLDER", tmp_path / "Shared Images")
    monkeypatch.setattr(image_import, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(marketdata, "fetch_quotes", lambda syms: ({s: {**quote(s, PRICES[s], clock,
        kind="CRYPTOCURRENCY" if s.endswith("-USD") else "ETF"), "bars": [], "prev_close": PRICES[s]}
        for s in syms if s in PRICES}, {}))
    other = llm.call

    def fake_call(stage, system, data, schema, images=None):
        if stage == "image_reader":
            if isinstance(reading, Exception):
                raise reading
            return reading
        return other(stage, system, data, schema, images)
    monkeypatch.setattr(llm, "call", fake_call)
    image_import.AUTO.update(state="idle", problems=[], result=None, profile_id=None, experiment_id=None)
    image_import.JOBS.clear()


def drop(tmp_path, name="IMG_1.png", size=(400, 600)):
    folder = tmp_path / "Shared Images"
    folder.mkdir(exist_ok=True)
    p = folder / name
    p.write_bytes(png(*size))
    return p


def wait_for(states=("done", "needs_review", "error")):
    for _ in range(200):
        if image_import.AUTO["state"] in states and not pipeline.busy():
            return image_import.AUTO
        time.sleep(0.05)
    raise AssertionError(f"stuck in {image_import.AUTO['state']}")


def test_waits_until_copying_has_finished(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    setup(monkeypatch, tmp_path, clock)
    monkeypatch.setattr(image_import, "SETTLE_SECONDS", 3600)
    drop(tmp_path)                                            # just arrived: the rest of the batch may be coming
    image_import.watch_tick()
    assert image_import.AUTO["state"] == "idle" and not image_import.JOBS


def test_good_screenshots_become_a_running_portfolio(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    setup(monkeypatch, tmp_path, clock)
    p = drop(tmp_path)
    image_import.watch_tick()
    a = wait_for()
    assert a["state"] == "done", a["message"]
    client = TestClient(web.app)
    st = client.get("/api/status").json()
    e = st["experiment"]
    assert e and e["notes"] == f"profile:{a['profile_id']}" and st["config"]["enabled"] is True
    held = {h["symbol"]: h["qty"] for h in st["portfolio"]["positions"]}
    assert held == {"HYPE-USD": 4.3347, "LINK-USD": 22.8728, "BND": 22.15}
    assert st["portfolio"]["cash"] == 0.04 and e["account_mode"] == "limited_margin"
    assert abs(e["target_value"] - e["starting_equity"] * 1.10) < 0.01            # default goal: +10% ...
    assert e["target_date"] == "2026-10-04"                                         # ... in 10 days
    assert p.exists()                                                               # stays in the shared folder
    assert client.get("/api/portfolio/auto-build").json()["state"] == "done"
    jobs = len(image_import.JOBS)
    image_import.watch_tick()                                                       # ...and is never read twice
    assert len(image_import.JOBS) == jobs


def test_misread_quantity_is_caught_and_nothing_is_built(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    bad = {**GOOD, "holdings": [dict(GOOD["holdings"][0], quantity="43.347")] + GOOD["holdings"][1:]}
    setup(monkeypatch, tmp_path, clock, reading=bad)
    drop(tmp_path)
    image_import.watch_tick()
    a = wait_for()
    assert a["state"] == "needs_review" and any("add up" in p for p in a["problems"])
    with db.session() as con:
        assert con.execute("SELECT COUNT(*) FROM portfolio_profiles").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert a["result"]["holdings"]                                                  # kept for "Review and fix"


def test_no_total_visible_means_review(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    setup(monkeypatch, tmp_path, clock, reading={**GOOD, "total_value": ""})
    drop(tmp_path)
    image_import.watch_tick()
    a = wait_for()
    assert a["state"] == "needs_review" and any("total" in p for p in a["problems"])


def test_market_moves_since_the_screenshot_are_fine(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    PRICES_MOVED = {**PRICES, "LINK-USD": 15.0}                                       # +21% since the picture
    setup(monkeypatch, tmp_path, clock)
    monkeypatch.setattr(marketdata, "fetch_quotes", lambda syms: ({s: {**quote(s, PRICES_MOVED[s], clock,
        kind="CRYPTOCURRENCY" if s.endswith("-USD") else "ETF"), "bars": [], "prev_close": 1}
        for s in syms if s in PRICES_MOVED}, {}))
    r = image_import.check(image_import.merge([GOOD]))
    assert r["total_check"]["ok"] and not r["problems"]


def test_a_running_portfolio_is_never_replaced(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    client = TestClient(web.app)
    running = create(client)
    for _ in range(100):
        if not pipeline.busy():
            break
        time.sleep(0.05)
    setup(monkeypatch, tmp_path, clock)
    drop(tmp_path)
    image_import.watch_tick()
    a = wait_for()
    assert a["state"] == "done" and a["experiment_id"] is None and "only saved" in a["message"]
    assert client.get("/api/status").json()["experiment"]["id"] == running


def test_turned_off_means_untouched(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    setup(monkeypatch, tmp_path, clock)
    config.save_cfg({**config.cfg(), "screenshot_auto": False})
    p = drop(tmp_path)
    image_import.watch_tick()
    assert p.exists() and image_import.AUTO["state"] == "idle"


def test_unreadable_pictures_go_to_failed_not_a_loop(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    setup(monkeypatch, tmp_path, clock, reading=RuntimeError("model crashed"))
    p = drop(tmp_path)
    image_import.watch_tick()
    a = wait_for()
    assert a["state"] == "error" and p.exists()
    jobs = len(image_import.JOBS)
    image_import.watch_tick()                                                        # not retried in a loop
    assert image_import.AUTO["state"] == "error" and len(image_import.JOBS) == jobs


def test_a_replaced_picture_with_the_same_name_is_read_again(fakes, clock, monkeypatch, tmp_path):  # noqa: F811
    setup(monkeypatch, tmp_path, clock)
    drop(tmp_path)
    image_import.mark_seen([tmp_path / "Shared Images" / "IMG_1.png"])
    assert image_import.folder_files() == []
    drop(tmp_path, size=(500, 700))                                                  # new screenshot, same name
    assert [p.name for p in image_import.folder_files()] == ["IMG_1.png"]
