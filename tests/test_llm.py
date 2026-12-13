import json

import pytest

from trader import llm


def test_qwen35_uses_generate_and_others_use_chat(fresh_db):
    assert llm.endpoint_for("qwen3.5:9b") == "generate"
    assert llm.endpoint_for("gpt-oss:20b") == "chat"
    assert llm.endpoint_for("huihui_ai/qwen3.5-abliterated:27b") == "generate"


def test_schema_ignored_falls_back_to_other_endpoint(fresh_db, monkeypatch):
    seen = []

    def fake(endpoint, model, system, user, schema, opts, timeout=600, images=None):
        seen.append(endpoint)
        if endpoint == "chat":
            return json.dumps({"statements": []})  # the real qwen3.5 failure mode on /api/chat
        return json.dumps({"verdict": "AGREE", "reasons": [], "plain_english": "ok"})

    monkeypatch.setattr(llm, "_request", fake)
    out = llm.call("critic", "sys", {}, llm.VERDICT_SCHEMA)  # critic model is on chat first
    assert out["verdict"] == "AGREE" and seen == ["chat", "generate"]


def test_both_endpoints_bad_raises(fresh_db, monkeypatch):
    monkeypatch.setattr(llm, "_request", lambda *a: "")
    with pytest.raises(RuntimeError):
        llm.call("extractor", "sys", {}, llm.VERDICT_SCHEMA)


def test_gpt_oss_always_gets_reasoning_room(fresh_db):
    o = llm.options_for("critic", "gpt-oss:20b")
    assert o["think"] == "low" and o["options"]["num_predict"] >= 3000
    q = llm.options_for("critic", "qwen2.5-coder:14b")
    assert q["think"] is False
