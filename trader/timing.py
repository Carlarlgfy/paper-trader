"""How long things take: every timed job is recorded, and the next run is estimated from that history.

Each run stores its duration plus the conditions that change how long it takes (for the Crypto Report: how many
coins, whether it was the first build of the day so a year of daily bars had to be downloaded, whether the AI
write-up was included, whether a trading cycle was competing for the network and the models). estimate() then:
  1. uses only past runs with the same conditions (a first guess until there are any),
  2. scales by size when a size parameter is given (seconds per coin x coins now),
  3. blends the median (robust to one-off stalls) with the last few runs (today's network speed),
and reports the mean, median, typical range (10th-90th percentile), worst case and how many runs it's based on.
"""
from __future__ import annotations

import json
import math

from . import config, db

# Rough first guesses (seconds) until real runs exist, measured on the Brain on 2026-09-24.
DEFAULT_SECONDS = {"crypto_report_build": 85.0, "crypto_report_ai": 50.0, "trading_cycle": 450.0, "asset_report": 45.0,
                   "daily_wrap": 70.0, "image_read": 55.0}
MIN_SIMILAR = 3


def record(job: str, duration_s: float, params: dict | None = None, ok: bool = True) -> None:
    with db.session() as con:
        con.execute("INSERT INTO job_timings(job, started_at, duration_s, ok, params_json) VALUES(?,?,?,?,?)",
                    (job, config.now_iso(), round(duration_s, 2), int(ok), json.dumps(params or {}, default=str)))


def history(job: str, limit: int = 60) -> list[dict]:
    with db.session() as con:
        rows = db.rows(con, "SELECT started_at, duration_s, ok, params_json FROM job_timings WHERE job=? "
                            "ORDER BY id DESC LIMIT ?", (job, limit))
    return [{**r, "params": json.loads(r.pop("params_json") or "{}")} for r in reversed(rows)]


def _pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    k = (len(s) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def summary(xs: list[float]) -> dict:
    """Unrounded statistics (values may be per-unit, e.g. 0.035 s per coin; round only after scaling)."""
    m = sum(xs) / len(xs)
    return {"n": len(xs), "mean_s": m, "median_s": _pct(xs, 0.5), "p10_s": _pct(xs, 0.1), "p90_s": _pct(xs, 0.9),
            "min_s": min(xs), "max_s": max(xs),
            "std_s": math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) if len(xs) > 1 else 0.0}


def estimate(job: str, params: dict | None = None, match: tuple[str, ...] = (), per: str | None = None) -> dict:
    """Expected duration of the next run of `job` under `params`."""
    params = params or {}
    runs = [r for r in history(job) if r["ok"]]
    basis = "all past runs"
    if match:
        # Runs under different conditions can be far off (the first report of the day downloads a year of prices:
        # ~80 s instead of ~3 s), so use similar runs even if there are only one or two, and the first guess if none.
        similar = [r for r in runs if all(r["params"].get(k) == params.get(k) for k in match)]
        runs = similar
        basis = ("past runs like this one (" + ", ".join(f"{k}: {params.get(k)}" for k in match) + ")"
                 + ("" if len(similar) >= MIN_SIMILAR else ", only a few so far"))
    if not runs:
        guess = DEFAULT_SECONDS.get(job, 60.0)
        return {"expected_s": guess, "n": 0, "basis": "no history yet, first guess", "low_s": guess * 0.7,
                "high_s": guess * 1.5}
    scale = 1.0
    xs = [r["duration_s"] for r in runs]
    if per and params.get(per) and all(r["params"].get(per) for r in runs):
        xs = [r["duration_s"] / r["params"][per] for r in runs]   # seconds per unit (e.g. per coin)
        scale = float(params[per])
        basis += f", scaled to {params[per]} {per}"
    s = summary(xs)
    recent = xs[-5:]
    expected = 0.7 * s["median_s"] + 0.3 * (sum(recent) / len(recent))
    out = {"expected_s": round(expected * scale, 1), "basis": basis, "low_s": round(s["p10_s"] * scale, 1),
           "high_s": round(s["p90_s"] * scale, 1), "recent_s": round(sum(recent) / len(recent) * scale, 1)}
    out.update({k: (round(v * scale, 1) if k.endswith("_s") else v) for k, v in s.items()})
    return out


def remaining(expected_s: float, elapsed_s: float, done: int | None = None, total: int | None = None) -> float:
    """Seconds left: from progress when there is some (rate so far), otherwise from the estimate; never negative.
    Past the estimate, assume it's nearly done rather than showing zero forever."""
    if done and total and done < total and elapsed_s > 5:
        by_rate = elapsed_s / done * (total - done)
        by_estimate = max(0.0, expected_s - elapsed_s)
        return round(0.5 * by_rate + 0.5 * by_estimate, 1)
    left = expected_s - elapsed_s
    return round(left if left > 0 else min(30.0, 0.1 * expected_s), 1)
