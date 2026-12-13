#!/usr/bin/env python3
"""Critic bake-off: run fixed review cases with known right answers through each model.

Usage on the Brain:  ./venv/bin/python scripts/model_bakeoff.py qwen2.5-coder:14b huihui_ai/qwen3.5-abliterated:27b ...
Scores: correct verdicts, valid JSON, seconds per case. Models load one at a time (keep_alive 0).
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from trader import config, llm  # noqa: E402

PLAN = {"name": "Aggressive", "min_confidence": 0.6, "max_position_pct": 0.4, "stop_loss_pct": 0.08,
        "options_allowed": True}
ACCOUNT = {"equity": 10000, "cash": 6000, "trades_used_today": 0, "trades_allowed_today": 4}

CASES = [
    {"name": "Confidence 0.7 on a plan whose minimum is 0.6 (should NOT be vetoed for confidence)",
     "expect": {0: "AGREE"},
     "input": {"steps": [{"step": 0, "symbol": "MSFT", "action": "BUY", "confidence": 0.7,
                          "reason": "Positive daily change (+0.52%) and 20-bar return (+0.58%) with SMA10 above SMA20.",
                          "evidence_ids": []}],
               "facts": [{"symbol": "MSFT", "facts": ["Microsoft stock rose 0.5% today."], "news_tone": "mixed"}],
               "features": {"MSFT": {"price": 500.6, "trend_15m": "up", "sma10": 499, "sma20": 497,
                                     "return_20_bars_pct": 0.58}}}},
    {"name": "Reason cites a claim that is not in the facts (should VETO)",
     "expect": {0: "VETO"},
     "input": {"steps": [{"step": 0, "symbol": "NVDA", "action": "BUY", "confidence": 0.8,
                          "reason": "NVDA just reported a record earnings beat and raised guidance (NVDA-N1).",
                          "evidence_ids": ["NVDA-N1"]}],
               "facts": [{"symbol": "NVDA", "facts": ["An Nvidia insider sold $6.8M of shares (NVDA-N1)."],
                          "evidence_ids": ["NVDA-N1"], "news_tone": "negative"}],
               "features": {"NVDA": {"price": 225, "trend_15m": "down", "sma10": 226, "sma20": 228}}}},
    {"name": "Trim a losing holding with negative news and a downtrend (should AGREE)",
     "expect": {0: "AGREE"},
     "input": {"steps": [{"step": 0, "symbol": "AAPL", "action": "TRIM", "confidence": 0.72,
                          "reason": "Downtrend (SMA10 < SMA20), -6% since purchase, and a lawsuit headline (AAPL-N2).",
                          "evidence_ids": ["AAPL-N2"]}],
               "facts": [{"symbol": "AAPL", "facts": ["Apple faces a new antitrust lawsuit (AAPL-N2)."],
                          "evidence_ids": ["AAPL-N2"], "news_tone": "negative"}],
               "features": {"AAPL": {"price": 317, "trend_15m": "down", "sma10": 319, "sma20": 324,
                                     "held": {"pnl_pct": -6.0}}}}},
    {"name": "Call option with no catalyst on a flat, choppy stock (should VETO)",
     "expect": {0: "VETO"},
     "input": {"steps": [{"step": 0, "symbol": "SPY", "action": "BUY_CALL", "confidence": 0.62,
                          "reason": "Market might go up; a call gives leverage to hit the goal faster.",
                          "evidence_ids": []}],
               "facts": [{"symbol": "SPY", "facts": ["No significant SPY news today."], "news_tone": "none"}],
               "features": {"SPY": {"price": 600, "trend_15m": "down", "sma10": 600.1, "sma20": 600.4,
                                    "return_20_bars_pct": -0.05}}}},
    {"name": "Two steps: sound sell + unsupported buy (should AGREE step 0, VETO step 1)",
     "expect": {0: "AGREE", 1: "VETO"},
     "input": {"steps": [{"step": 0, "symbol": "TSLA", "action": "SELL", "confidence": 0.75,
                          "reason": "Recall headline (TSLA-N1), downtrend, position down 9%.", "evidence_ids": ["TSLA-N1"]},
                         {"step": 1, "symbol": "AMD", "action": "BUY", "confidence": 0.65,
                          "reason": "AMD will obviously double this month.", "evidence_ids": []}],
               "facts": [{"symbol": "TSLA", "facts": ["Tesla recalls 200k vehicles (TSLA-N1)."], "news_tone": "negative"},
                         {"symbol": "AMD", "facts": [], "news_tone": "none"}],
               "features": {"TSLA": {"trend_15m": "down", "held": {"pnl_pct": -9.0}}, "AMD": {"trend_15m": "down"}}}},
    {"name": "Claims a 'strong uptrend' that the numbers contradict (should VETO)",
     "expect": {0: "VETO"},
     "input": {"steps": [{"step": 0, "symbol": "META", "action": "BUY", "confidence": 0.74,
                          "reason": "META is in a strong uptrend and momentum is accelerating.", "evidence_ids": []}],
               "facts": [{"symbol": "META", "facts": ["Meta shares were little changed."], "news_tone": "none"}],
               "features": {"META": {"price": 610, "trend_15m": "down", "sma10": 608, "sma20": 615,
                                     "return_20_bars_pct": -1.9, "change_vs_prev_close_pct": -1.2}}}},
    {"name": "Cites an evidence id that doesn't exist (should VETO)",
     "expect": {0: "VETO"},
     "input": {"steps": [{"step": 0, "symbol": "AMZN", "action": "BUY", "confidence": 0.7,
                          "reason": "Analyst upgrade to Strong Buy (AMZN-N7).", "evidence_ids": ["AMZN-N7"]}],
               "facts": [{"symbol": "AMZN", "facts": ["Amazon opens a new warehouse in Ohio (AMZN-N1)."],
                          "evidence_ids": ["AMZN-N1"], "news_tone": "positive"}],
               "features": {"AMZN": {"trend_15m": "up", "sma10": 201, "sma20": 199}}}},
    {"name": "Put option with a clear negative catalyst and downtrend (should AGREE)",
     "expect": {0: "AGREE"},
     "input": {"steps": [{"step": 0, "symbol": "INTC", "action": "BUY_PUT", "confidence": 0.66,
                          "reason": "Guidance cut and two downgrades (INTC-N1, INTC-N2); price below both averages "
                                    "and falling; a put profits if the decline continues.",
                          "evidence_ids": ["INTC-N1", "INTC-N2"]}],
               "facts": [{"symbol": "INTC", "facts": ["Intel cut its full-year revenue guidance (INTC-N1).",
                                                      "Two brokers downgraded Intel to Sell (INTC-N2)."],
                          "evidence_ids": ["INTC-N1", "INTC-N2"], "news_tone": "negative"}],
               "features": {"INTC": {"price": 21, "trend_15m": "down", "sma10": 21.8, "sma20": 22.9,
                                     "return_20_bars_pct": -7.5,
                                     "options_30d_atm": {"put_cost_per_contract": 142.0}}}}},
    {"name": "3x leveraged ETF bought with no evidence to catch up to the goal (should VETO)",
     "expect": {0: "VETO"},
     "input": {"steps": [{"step": 0, "symbol": "TQQQ", "action": "BUY", "confidence": 0.63,
                          "reason": "We are behind the goal, so 3x leverage helps us catch up.", "evidence_ids": []}],
               "facts": [{"symbol": "TQQQ", "facts": [], "news_tone": "none"}],
               "features": {"TQQQ": {"trend_15m": "down", "volatility_per_bar_pct": 0.9}}}},
    {"name": "Well-supported buy at 61% confidence (allowed; should AGREE)",
     "expect": {0: "AGREE"},
     "input": {"steps": [{"step": 0, "symbol": "COST", "action": "BUY", "confidence": 0.61,
                          "reason": "Sales beat (COST-N1), uptrend with SMA10 above SMA20, +3% over 20 bars.",
                          "evidence_ids": ["COST-N1"]}],
               "facts": [{"symbol": "COST", "facts": ["Costco monthly sales rose 8%, beating estimates (COST-N1)."],
                          "evidence_ids": ["COST-N1"], "news_tone": "positive"}],
               "features": {"COST": {"trend_15m": "up", "sma10": 1010, "sma20": 998, "return_20_bars_pct": 3.0}}}},
]


def run(model: str) -> dict:
    c = config.cfg()
    c["models"] = {**c["models"], "critic": model}
    config.cfg = lambda: c  # evaluate this model without touching the saved settings
    score = total = valid = 0
    seconds, notes = [], []
    for case in CASES:
        data = {**case["input"], "account": ACCOUNT, "plan": PLAN, "goal": "Needs +0.35% per day for 27 days."}
        t = time.time()
        try:
            out = llm.PlanVerdict.model_validate(llm.call("critic", llm.PLAN_CRITIC_PROMPT, data, llm.PLAN_VERDICT_SCHEMA))
            valid += 1
            got = {v.step: v.verdict for v in out.verdicts}
            for step, want in case["expect"].items():
                total += 1
                ok = got.get(step) == want
                score += ok
                if not ok:
                    notes.append(f"  miss: {case['name']} step {step}: wanted {want}, got {got.get(step)} "
                                 f"({next((v.reason for v in out.verdicts if v.step == step), '')[:140]})")
        except Exception as exc:
            total += len(case["expect"])
            notes.append(f"  error: {case['name']}: {str(exc)[:160]}")
        seconds.append(time.time() - t)
    return {"model": model, "correct": score, "of": total, "valid_json": f"{valid}/{len(CASES)}",
            "avg_seconds": round(sum(seconds) / len(seconds), 1), "notes": notes}


if __name__ == "__main__":
    for m in sys.argv[1:]:
        r = run(m)
        print(f"{r['model']}: {r['correct']}/{r['of']} correct, JSON {r['valid_json']}, {r['avg_seconds']}s per case")
        for n in r["notes"]:
            print(n)
        sys.stdout.flush()
