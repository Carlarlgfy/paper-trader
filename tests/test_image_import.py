"""Portfolio from screenshots: the vision model's reading is merged and checked by code."""
import base64
import io
import time

from PIL import Image

from fastapi.testclient import TestClient

from trader import image_import, llm, marketdata, web
from tests.conftest import quote

def png(w=1320, h=2000) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "black").save(buf, "PNG")
    return buf.getvalue()


PNG = "data:image/png;base64," + base64.b64encode(png()).decode()


def test_numbers_are_parsed_as_printed():
    assert image_import.num("$84,174.97") == 84174.97
    assert image_import.num("0.058353 shares") == 0.058353
    assert image_import.num("") is None and image_import.num("n/a") is None


def fake_quotes(monkeypatch, clock, prices):
    monkeypatch.setattr(marketdata, "fetch_quotes", lambda syms: ({s: {**quote(s, prices[s], clock,
        kind="CRYPTOCURRENCY" if s.endswith("-USD") else ("ETF" if s == "BND" else "EQUITY")), "name": s}
        for s in syms if s in prices}, {}))


def test_merge_and_check_like_the_real_screenshots(fresh_db, clock, monkeypatch):
    fake_quotes(monkeypatch, clock, {"HYPE-USD": 93.0, "BTC-USD": 84000.0, "AAPL": 336.0, "BND": 70.8})
    reads = [
        {"holdings": [], "total_value": "$2,361.89", "buying_power": "$0.04", "cash": ""},
        {"holdings": [{"symbol": "HYPE", "section": "crypto", "quantity": "4.3347", "shown_value": "$92.82"},
                      {"symbol": "BTC", "section": "crypto", "quantity": "0.0005123", "shown_value": "$84,174.97"}],
         "total_value": "", "buying_power": "", "cash": ""},
        {"holdings": [{"symbol": "AAPL", "section": "stocks", "quantity": "0.058353 shares", "shown_value": "$336.05"},
                      {"symbol": "BND", "section": "stocks", "quantity": "22.15 shares", "shown_value": "$1,568.00"},
                      {"symbol": "HYPE", "section": "crypto", "quantity": "", "shown_value": ""}],   # seen twice
         "total_value": "", "buying_power": "", "cash": ""}]
    r = image_import.check(image_import.merge(reads))
    by = {h["symbol"]: h for h in r["holdings"]}
    assert set(by) == {"HYPE", "BTC", "AAPL", "BND"}
    assert by["HYPE"]["asset"] == "crypto" and by["HYPE"]["qty"] == 4.3347 and by["HYPE"]["avg_cost"] == 92.82
    assert by["BND"]["asset"] == "bonds" and by["BND"]["avg_cost"] is None and not by["BND"]["flags"]  # row showed value
    assert r["cash"] == 0.04 and r["cash_source"] == "buying power"
    assert r["total_check"]["on_screenshot"] == 2361.89


def test_unknown_symbols_and_unreadable_rows_are_flagged(fresh_db, clock, monkeypatch):
    fake_quotes(monkeypatch, clock, {"BTC-USD": 84000.0})
    r = image_import.check(image_import.merge([{"holdings": [
        {"symbol": "ZZZQ", "section": "stocks", "quantity": "3", "shown_value": "$5"},
        {"symbol": "BTC", "section": "crypto", "quantity": "", "shown_value": "$84,000"}],
        "total_value": "", "buying_power": "", "cash": ""}]))
    by = {h["symbol"]: h for h in r["holdings"]}
    assert any("no live price" in f for f in by["ZZZQ"]["flags"])
    assert any("quantity not readable" in f for f in by["BTC"]["flags"])


def test_job_reads_every_image_and_reports_progress(fresh_db, clock, monkeypatch):
    fake_quotes(monkeypatch, clock, {"ETH-USD": 2700.0})
    seen = []

    def fake_call(stage, system, data, schema, images=None):
        seen.append((stage, len(images)))
        return {"holdings": [{"symbol": "ETH", "section": "crypto", "quantity": "0.5", "shown_value": "$2,690"}],
                "total_value": "", "buying_power": "", "cash": "$10"}
    monkeypatch.setattr(llm, "call", fake_call)
    client = TestClient(web.app)
    job = client.post("/api/portfolio/from-images", json={"images": [PNG, PNG]}).json()
    for _ in range(50):
        st = client.get(f"/api/portfolio/from-images/{job['job_id']}").json()
        if st["status"] != "running":
            break
        time.sleep(0.05)
    assert st["status"] == "done" and st["done"] == 2 and seen == [("image_reader", 1), ("image_reader", 1)]
    assert st["result"]["holdings"][0]["symbol"] == "ETH" and st["result"]["cash"] == 10


def test_bad_uploads_are_refused(fresh_db):
    client = TestClient(web.app)
    assert client.post("/api/portfolio/from-images", json={"images": []}).status_code == 400
    assert client.post("/api/portfolio/from-images", json={"images": ["not base64!!"]}).status_code == 400
    assert client.post("/api/portfolio/from-images", json={"images": [PNG] * 9}).status_code == 400



def test_images_are_shrunk_for_the_vision_model():
    out = Image.open(io.BytesIO(base64.b64decode(image_import.prepare(png()))))
    assert max(out.size) == image_import.MAX_SIDE and out.format == "JPEG"


def test_pictures_in_the_shared_folder_are_read_once(fresh_db, clock, monkeypatch, tmp_path):
    fake_quotes(monkeypatch, clock, {"ETH-USD": 2700.0})
    monkeypatch.setattr(image_import, "FOLDER", tmp_path / "Shared Images")
    monkeypatch.setattr(llm, "call", lambda *a, **k: {"holdings": [{"symbol": "ETH", "section": "crypto",
                        "quantity": "1", "shown_value": "$2,700"}], "total_value": "", "buying_power": "", "cash": ""})
    client = TestClient(web.app)
    assert client.post("/api/portfolio/from-folder").status_code == 400          # empty folder: clear message
    (tmp_path / "Shared Images" / "IMG_1.png").write_bytes(png(400, 600))
    (tmp_path / "Shared Images" / "notes.txt").write_text("not a picture")
    job = client.post("/api/portfolio/from-folder").json()
    assert job["files"] == ["IMG_1.png"]
    for _ in range(50):
        st = client.get(f"/api/portfolio/from-images/{job['job_id']}").json()
        if st["status"] != "running":
            break
        time.sleep(0.05)
    assert st["status"] == "done"
    assert (tmp_path / "Shared Images" / "IMG_1.png").exists()                      # left in place
    assert client.post("/api/portfolio/from-folder").status_code == 400            # nothing new to read



def test_time_left_counts_down_per_picture(fresh_db):
    now = time.time()
    image_import.JOBS["t"] = {"status": "running", "done": 1, "total": 3, "started_at": now - 100, "last_done_at": now - 20,
                              "result": None, "error": None, "estimate": {"per_image_s": 50, "expected_s": 150}}
    assert image_import.status("t")["remaining_s"] == 30 + 50                # 30 s left on this one + one more
    image_import.JOBS["t"]["last_done_at"] = now - 70                         # slower than usual: never below 5 s
    assert image_import.status("t")["remaining_s"] == 5 + 50
