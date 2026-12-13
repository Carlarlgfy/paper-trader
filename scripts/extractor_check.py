#!/usr/bin/env python3
"""Fact-reader check on the latest real evidence: schema validity, symbol coverage, cited ids exist, speed.

Usage on the Brain:  ./venv/bin/python scripts/extractor_check.py qwen3.5:9b huihui_ai/qwen3.5-abliterated:9b
"""
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from trader import config, evidence, llm  # noqa: E402

row = sqlite3.connect(ROOT / "data" / "paper_trader.sqlite3").execute(
    "SELECT payload FROM data_collections WHERE status='OK' ORDER BY id DESC LIMIT 1").fetchone()
ev = json.loads(row[0])
symbols = sorted(ev["symbols"])[:6]
compact = evidence.compact(ev, symbols)
valid_ids = {i["id"] for s in compact["symbols"].values() for k in ("news", "discussion", "filings") for i in s[k]}

for model in sys.argv[1:]:
    c = config.cfg()
    c["models"] = {**c["models"], "extractor": model}
    config.cfg = lambda c=c: c
    t = time.time()
    try:
        out = llm.Facts.model_validate(llm.call("extractor", llm.EXTRACTOR_PROMPT,
                                                {"evidence": compact, "held": []}, llm.facts_schema(symbols)))
        covered = {f.symbol for f in out.symbols}
        cited = [i for f in out.symbols for i in f.evidence_ids]
        bogus = [i for i in cited if i not in valid_ids]
        print(f"{model}: valid, covered {len(covered)}/{len(symbols)} symbols, {sum(len(f.facts) for f in out.symbols)} facts, "
              f"{len(cited)} citations ({len(bogus)} invented), {time.time() - t:.0f}s, candidate={out.candidate}")
    except Exception as exc:
        print(f"{model}: FAILED after {time.time() - t:.0f}s: {str(exc)[:200]}")
    sys.stdout.flush()
