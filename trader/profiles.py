"""Saved portfolios the user can pick and run. Each run starts a fresh, separately tracked portfolio."""
from __future__ import annotations

import json
import sqlite3

from . import assets, config, experiments

FIELDS = ("name", "cash", "account_mode", "holdings", "plan", "target_value", "target_date", "max_trades_per_day", "focus")


def save(con: sqlite3.Connection, payload: dict, profile_id: int | None = None) -> int:
    data = {k: payload.get(k) for k in FIELDS}
    data["name"] = (str(data.get("name") or "").strip() or "My portfolio")[:60]
    experiments.validate(data)  # same checks as running it
    now = config.now_iso()
    if profile_id:
        if not con.execute("SELECT 1 FROM portfolio_profiles WHERE id=?", (profile_id,)).fetchone():
            raise ValueError("That saved portfolio no longer exists")
        con.execute("UPDATE portfolio_profiles SET name=?, updated_at=?, payload_json=? WHERE id=?",
                    (data["name"], now, json.dumps(data), profile_id))
        return profile_id
    return con.execute("INSERT INTO portfolio_profiles(name,created_at,updated_at,payload_json) VALUES(?,?,?,?)",
                       (data["name"], now, now, json.dumps(data))).lastrowid


def get(con: sqlite3.Connection, profile_id: int) -> dict:
    r = con.execute("SELECT * FROM portfolio_profiles WHERE id=?", (profile_id,)).fetchone()
    if not r:
        raise ValueError("That saved portfolio no longer exists")
    out = dict(r)
    out["payload"] = json.loads(out.pop("payload_json"))
    return out


def list_all(con: sqlite3.Connection) -> list[dict]:
    rows = []
    for r in con.execute("SELECT id FROM portfolio_profiles ORDER BY COALESCE(last_run_at, updated_at) DESC"):
        p = get(con, r["id"])
        pl = p["payload"]
        mix = {"cash": float(pl.get("cash") or 0), "stocks": 0.0, "bonds": 0.0, "crypto": 0.0}
        for h in pl.get("holdings") or []:
            sym = assets.normalize(str(h.get("symbol", "")), h.get("asset"))
            if h.get("amount"):
                mix[assets.asset_class(sym) if not h.get("asset") else h["asset"]] += float(h["amount"])
        p["summary"] = {"holdings": [assets.normalize(str(h.get("symbol", "")), h.get("asset"))
                                     for h in pl.get("holdings") or []],
                        "dollars_entered": mix}
        rows.append(p)
    return rows


def delete(con: sqlite3.Connection, profile_id: int) -> None:
    con.execute("DELETE FROM portfolio_profiles WHERE id=?", (profile_id,))


def run_payload(con: sqlite3.Connection, profile_id: int) -> dict:
    p = get(con, profile_id)
    return {**p["payload"], "roll_target_date": True, "notes": f"profile:{profile_id}"}


def mark_run(con: sqlite3.Connection, profile_id: int, experiment_id: int) -> None:
    con.execute("UPDATE portfolio_profiles SET last_experiment_id=?, last_run_at=? WHERE id=?",
                (experiment_id, config.now_iso(), profile_id))
