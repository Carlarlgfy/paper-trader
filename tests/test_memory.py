"""The day's second brain (memory.py) and context budgeting (llm.fit)."""
import json

from fastapi.testclient import TestClient

from trader import db, llm, memory, pipeline, web
from tests.test_pipeline_web import create, fakes  # noqa: F401  (fixture)


def test_notes_are_filed_by_compartment_and_recalled(fresh_db, clock):
    with db.session() as con:
        memory.write(con, "asset", "SOL-USD", "cycle_snapshot", "price 200; up/trending; odds 48% EV +1.2% long")
        memory.write(con, "class", "crypto", "scan", "scanned 89 coins; SOL +6%")
        memory.write(con, "macro", "market", "backdrop", "Fear&Greed 70 Greed")
        memory.write(con, "portfolio", "journal", "decision", "BUY SOL-USD -> FILLED")
        memory.write(con, "asset", "AAPL", "cycle_snapshot", "should not be recalled for SOL")
    got = memory.recall(["SOL-USD"])
    assert list(got["assets"]) == ["SOL-USD"] and "EV +1.2%" in got["assets"]["SOL-USD"][0]
    assert got["crypto"] and got["macro"] and got["portfolio"]
    assert set(memory.today()) == {"asset", "class", "macro", "portfolio"}


def test_notes_are_short_and_recall_respects_budget(fresh_db, clock):
    with db.session() as con:
        memory.write(con, "asset", "BTC-USD", "x", "y" * 5000)
        for i in range(40):
            memory.write(con, "asset", f"C{i}-USD", "x", "note " * 50)
    with db.session() as con:
        assert max(len(r[0]) for r in con.execute("SELECT text FROM memory_notes")) <= memory.MAX_NOTE
    got = memory.recall([f"C{i}-USD" for i in range(40)], budget_chars=2000)
    assert len(json.dumps(got)) <= 2000


def test_yesterdays_notes_are_labelled_and_older_ones_ignored(fresh_db, clock):
    clock.set(2026, 9, 22, 14, 0)
    with db.session() as con:
        memory.write(con, "asset", "ETH-USD", "x", "two days ago")
    clock.set(2026, 9, 23, 14, 0)
    with db.session() as con:
        memory.write(con, "asset", "ETH-USD", "x", "yesterday note")
    clock.set(2026, 9, 24, 14, 0)
    notes = memory.recall(["ETH-USD"])["assets"]["ETH-USD"]
    assert len(notes) == 1 and notes[0].startswith("yesterday") and "two days" not in notes[0]


def test_cycle_writes_memory_and_next_cycle_recalls_it(fakes, monkeypatch):  # noqa: F811
    seen = {}
    real = llm.call

    def spy(stage, system, data, schema, images=None):
        seen[stage] = data
        return real(stage, system, data, schema, images)
    monkeypatch.setattr(llm, "call", spy)
    client = TestClient(web.app)
    create(client)
    assert pipeline.run_cycle("manual")["status"] == "ok"
    assert seen["strategist"]["memory_today"]["assets"] == {}          # nothing yet on the first cycle
    notes = client.get("/api/memory").json()["notes"]
    assert "MSFT" in notes["asset"] and "BUY MSFT -> FILLED" in notes["portfolio"]["journal"][0]["text"]
    assert pipeline.run_cycle("manual")["status"] == "ok"
    assert "MSFT" in seen["strategist"]["memory_today"]["assets"]
    assert any("BUY MSFT" in x for x in seen["strategist"]["memory_today"]["portfolio"])


def test_fit_leaves_small_inputs_alone(fresh_db):
    data = {"features": {"A": {"price": 1}}, "account": {"cash": 5}}
    out, opts, notes = llm.fit("critic", "gpt-oss:20b", "sys", data)
    assert out == data and notes == [] and opts["options"]["num_ctx"] == 12288


def test_fit_grows_window_then_trims_lowest_ranked(fresh_db):
    features = {f"S{i}": {"price": i, "why_picked": "x" * 300, "news": ["headline " * 20] * 8} for i in range(60)}
    data = {"account": {"holdings": [f"S{i}" for i in range(30)]}, "features": features}
    out, opts, notes = llm.fit("strategist", "gpt-oss:20b", "sys", data)
    o = opts["options"]
    assert o["num_ctx"] == llm.CTX_CAP
    assert llm.estimate_tokens(json.dumps(out, separators=(",", ":"))) + o["num_predict"] <= o["num_ctx"]
    assert "S0" in out["features"] and len(out["features"]) < 60   # top-ranked kept, tail dropped
    assert out["account"] == data["account"]                         # protected sections are never cut
    assert len(data["features"]) == 60 and notes                     # original untouched; trims reported
