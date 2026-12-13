"""Start a portfolio run: one code path for the Start button and for portfolios built automatically from screenshots."""
from __future__ import annotations

import threading

from . import assets, config, db, experiments, marketdata, pipeline, profiles


class Busy(RuntimeError):
    """A trading cycle is running; starting or switching now would interrupt it."""


def quotes_for(payload: dict) -> dict:
    syms = [assets.normalize(str(h.get("symbol", "")), h.get("asset")) for h in payload.get("holdings") or []
            if h.get("symbol")]
    quotes, _errors = marketdata.fetch_quotes(syms + ["SPY"])
    return quotes


def launch(payload: dict, quotes: dict, start: bool, analyze_now: bool, profile_id: int | None = None) -> dict:
    """Create the run (the previous one is archived read-only). Raises Busy or ValueError (bad portfolio)."""
    if pipeline.busy():
        raise Busy("The bot is in the middle of an analysis (a few minutes). Try again shortly.")
    c = config.cfg()
    was_enabled = bool(c.get("enabled"))
    c["enabled"] = False                    # automation is paused for the switch
    config.save_cfg(c)
    try:
        with db.session() as con:
            exp_id = experiments.create(con, payload, quotes)
            if profile_id:
                profiles.mark_run(con, profile_id, exp_id)
            db.event(con, "INFO", "EXPERIMENT", "Portfolio started; the previous one is archived read-only", {}, exp_id)
    except ValueError:
        c["enabled"] = was_enabled
        config.save_cfg(c)
        raise
    if start:
        c["enabled"] = True
        config.save_cfg(c)
        with db.session() as con:
            db.event(con, "INFO", "CONTROL", "Automation started", {}, exp_id)
            experiments.log(con, exp_id, "user", "started", None, None)
    if analyze_now and not pipeline.busy():
        threading.Thread(target=pipeline.run_cycle, args=("manual",), daemon=True).start()
    return {"ok": True, "experiment_id": exp_id, "started": start}
