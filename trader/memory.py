"""The day's "second brain": short, categorized notes written after each analysis and recalled later.

Compartments (scope -> key):
  asset     -> "SOL-USD"        one line per look at an asset (price, move, technicals, odds, chart, news tone)
  class     -> "crypto"/"stocks" what the scan saw across the asset class
  macro     -> "market"          Fear & Greed, prediction-market odds, funding crowding
  portfolio -> "journal"         what the bot decided and what happened
  report    -> "SOL-USD"         the Daily Analysis headline/verdict

Notes are short strings (at most ~300 characters), so recalling a day's worth for 10 assets stays around 2-3k
characters, well inside a small local model's context window. Recall prefers today's newest notes and adds one
note from the previous day for continuity.
"""
from __future__ import annotations

import json
from datetime import timedelta

from . import config, db, market_calendar

MAX_NOTE = 300


def _clip(text: str, n: int = MAX_NOTE) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def write(con, scope: str, key: str, kind: str, text: str, data: dict | None = None, cycle_id: str | None = None) -> None:
    con.execute("INSERT INTO memory_notes(market_date,scope,key,kind,text,data_json,created_at,cycle_id) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (market_calendar.market_date().isoformat(), scope, key, kind, _clip(text),
                 json.dumps(data, default=str) if data else None, config.now_iso(), cycle_id))


def _et(ts: str) -> str:
    from datetime import datetime
    return datetime.fromisoformat(ts).astimezone(config.ET).strftime("%H:%M")


def recall(symbols: list[str], per_key: int = 3, budget_chars: int = 2800) -> dict:
    """Recent notes for these assets, their classes, the macro backdrop and the portfolio journal."""
    today = market_calendar.market_date()
    yesterday = (today - timedelta(days=1)).isoformat()
    out: dict = {"assets": {}, "crypto": [], "stocks": [], "macro": [], "portfolio": []}
    with db.session() as con:

        def notes(scope, key, n):
            rows = con.execute("SELECT created_at, market_date, text FROM memory_notes WHERE scope=? AND key=? AND "
                               "market_date IN (?, ?) ORDER BY id DESC LIMIT ?",
                               (scope, key, today.isoformat(), yesterday, n)).fetchall()
            return [("yesterday " if r["market_date"] == yesterday else "") + _et(r["created_at"]) + " " + r["text"]
                    for r in reversed(rows)]
        for s in symbols:
            got = notes("report", s, 1) + notes("asset", s, per_key)
            if got:
                out["assets"][s] = got
        out["crypto"] = notes("class", "crypto", 2)
        out["stocks"] = notes("class", "stocks", 2)
        out["macro"] = notes("macro", "market", 2)
        out["portfolio"] = notes("portfolio", "journal", 4)
    # Enforce the budget: drop the oldest asset notes first, then the oldest journal lines.
    def size():
        return len(json.dumps(out))
    while size() > budget_chars:
        longest = max(out["assets"].values(), key=len, default=[])
        if len(longest) > 1:
            longest.pop(0)
        elif len(out["portfolio"]) > 1:
            out["portfolio"].pop(0)
        elif out["assets"]:
            out["assets"].pop(next(reversed(out["assets"])))
        else:
            break
    return out


def remember_cycle(con, cycle_id: str, plan_record: dict, features: dict, facts: dict | None, mctx: dict,
                   scan_universe: dict) -> None:
    """Summarize one cycle into compartment notes."""
    tone = {f.get("symbol"): f.get("news_tone") for f in (facts or {}).get("symbols", [])}
    top_fact = {f.get("symbol"): (f.get("facts") or [""])[0] for f in (facts or {}).get("symbols", [])}
    for sym, f in features.items():
        if sym.startswith("/"):
            continue
        t, st = f.get("technicals") or {}, f.get("setup") or {}
        best = st.get("best") or {}
        side = st.get(best.get("direction")) or {}
        move = f.get("change_24h_pct", f.get("change_vs_prev_close_pct"))
        parts = [f"${f.get('price'):,.6g}" if f.get("price") else "",
                 f"{move:+.1f}% {'24h' if 'change_24h_pct' in f else 'today'}" if move is not None else "",
                 f"{t.get('label')}/{t.get('regime')}" if t else "",
                 f"odds {side.get('p_target', 0):.0%} EV {best.get('move_ev_pct'):+.2f}% {best.get('direction')}"
                 if best.get("move_ev_pct") is not None else "",
                 f"chart {f['chart_read']['bias']}" if f.get("chart_read") else "",
                 f"news {tone.get(sym)}" if tone.get(sym) and tone.get(sym) != "none" else "",
                 top_fact.get(sym, "")[:90]]
        write(con, "asset", sym, "cycle_snapshot", "; ".join(p for p in parts if p), cycle_id=cycle_id)
    crypto = [s for s in features if s.endswith("-USD")]
    stocks = [s for s in features if not s.endswith("-USD") and not s.startswith("/")]
    if crypto:
        write(con, "class", "crypto", "scan", f"scanned {scan_universe.get('crypto', 0)} coins; shortlisted "
              + ", ".join(f"{s.removesuffix('-USD')} {features[s].get('change_24h_pct', 0) or 0:+.1f}%" for s in crypto[:6]),
              cycle_id=cycle_id)
    if stocks:
        write(con, "class", "stocks", "scan", f"scanned {scan_universe.get('stocks', 0)} stocks; shortlisted "
              + ", ".join(stocks[:6]), cycle_id=cycle_id)
    fg = (mctx or {}).get("fear_greed") or {}
    odds = (mctx or {}).get("prediction_market_odds") or []
    if fg or odds:
        write(con, "macro", "market", "backdrop",
              (f"Fear&Greed {fg.get('value')} {fg.get('label')}; " if fg else "")
              + "; ".join(f"{o['question'][:60]} {o['implied_probability']:.0%}" for o in odds[:2]), cycle_id=cycle_id)
    steps = plan_record.get("steps") or []
    acts = [f"{s['action']} {s['symbol']} -> {s.get('status', '?')}" for s in steps if s["action"] != "HOLD"]
    write(con, "portfolio", "journal", "decision",
          ("; ".join(acts) if acts else "held (nothing beat cash)") + " | " + (plan_record.get("strategy") or "")[:150],
          cycle_id=cycle_id)


def today(date: str | None = None) -> dict:
    d = date or market_calendar.market_date().isoformat()
    with db.session() as con:
        rows = db.rows(con, "SELECT scope, key, kind, text, created_at FROM memory_notes WHERE market_date=? ORDER BY id",
                       (d,))
    out: dict = {}
    for r in rows:
        out.setdefault(r["scope"], {}).setdefault(r["key"], []).append({"at": _et(r["created_at"]), "kind": r["kind"],
                                                                        "text": r["text"]})
    return out
