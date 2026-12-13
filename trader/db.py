"""SQLite connection, schema and the v1 -> v2 migration.

The same code path builds a fresh database and upgrades a v1 one: the original
v1 tables are created if missing, then v2 columns and tables are added. Nothing
is ever deleted; v1 rows are assigned to an archived "legacy" experiment.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager

from . import config

SCHEMA_VERSION = 2
lock = threading.RLock()

V1_TABLES = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, level TEXT NOT NULL,
  kind TEXT NOT NULL, message TEXT NOT NULL, details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS cycles (
  id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL, market_snapshot TEXT NOT NULL DEFAULT '{}',
  evidence_snapshot TEXT NOT NULL DEFAULT '{}', error TEXT
);
CREATE TABLE IF NOT EXISTS model_runs (
  id INTEGER PRIMARY KEY, cycle_id TEXT NOT NULL, ts TEXT NOT NULL,
  stage TEXT NOT NULL, model TEXT NOT NULL, input_json TEXT NOT NULL,
  output_json TEXT, duration_s REAL, status TEXT NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, cycle_id TEXT NOT NULL, ts TEXT NOT NULL,
  symbol TEXT NOT NULL, action TEXT NOT NULL, confidence REAL NOT NULL,
  rationale TEXT NOT NULL, approved INTEGER NOT NULL, risk_result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, cycle_id TEXT NOT NULL, ts TEXT NOT NULL,
  symbol TEXT NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL,
  price REAL NOT NULL, notional REAL NOT NULL, status TEXT NOT NULL,
  reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS positions (
  symbol TEXT PRIMARY KEY, qty REAL NOT NULL, avg_price REAL NOT NULL,
  opened_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, cash REAL NOT NULL,
  positions_value REAL NOT NULL, total REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS data_collections (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, trigger TEXT NOT NULL,
  status TEXT NOT NULL, watchlist TEXT NOT NULL, payload TEXT,
  source_health TEXT NOT NULL DEFAULT '{}', error TEXT
);
"""

V2_TABLES = """
CREATE TABLE IF NOT EXISTS experiments (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL,
  archived_at TEXT, status TEXT NOT NULL, account_mode TEXT NOT NULL DEFAULT 'cash',
  starting_cash REAL NOT NULL, starting_equity REAL NOT NULL,
  target_value REAL, target_date TEXT, plan_version_id INTEGER, notes TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS experiment_events (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, ts TEXT NOT NULL,
  actor TEXT NOT NULL, action TEXT NOT NULL, before_json TEXT, after_json TEXT
);
CREATE TABLE IF NOT EXISTS plan_versions (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, template TEXT NOT NULL,
  version INTEGER NOT NULL, params_json TEXT NOT NULL, description TEXT NOT NULL,
  created_at TEXT NOT NULL, created_by TEXT NOT NULL DEFAULT 'user'
);
CREATE TABLE IF NOT EXISTS cash_ledger (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, ts TEXT NOT NULL,
  kind TEXT NOT NULL, amount REAL NOT NULL, settles_on TEXT, order_id INTEGER, note TEXT
);
CREATE TABLE IF NOT EXISTS lots (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, symbol TEXT NOT NULL,
  qty REAL NOT NULL, remaining_qty REAL NOT NULL, cost_per_share REAL NOT NULL,
  opened_at TEXT NOT NULL, order_id INTEGER, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS portfolio_snapshots (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, ts TEXT NOT NULL,
  cash REAL NOT NULL, settled_cash REAL NOT NULL, positions_value REAL NOT NULL,
  cost_basis REAL NOT NULL, equity REAL NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS marks (
  symbol TEXT PRIMARY KEY, price REAL NOT NULL, ts TEXT NOT NULL, source TEXT NOT NULL,
  instrument_type TEXT, exchange TEXT, name TEXT, fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS benchmarks (
  experiment_id INTEGER NOT NULL, name TEXT NOT NULL, state_json TEXT NOT NULL,
  updated_at TEXT NOT NULL, PRIMARY KEY (experiment_id, name)
);
CREATE TABLE IF NOT EXISTS benchmark_snapshots (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, name TEXT NOT NULL,
  ts TEXT NOT NULL, equity REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_reports (
  experiment_id INTEGER NOT NULL, market_date TEXT NOT NULL, created_at TEXT NOT NULL,
  report_json TEXT NOT NULL, lesson TEXT, PRIMARY KEY (experiment_id, market_date)
);
CREATE TABLE IF NOT EXISTS portfolio_profiles (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  payload_json TEXT NOT NULL, last_experiment_id INTEGER, last_run_at TEXT
);
CREATE TABLE IF NOT EXISTS recurring (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, symbol TEXT NOT NULL, amount REAL NOT NULL,
  frequency TEXT NOT NULL, next_run TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
  last_run TEXT, last_result TEXT
);
CREATE TABLE IF NOT EXISTS asset_reports (
  market_date TEXT NOT NULL, symbol TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  price_at REAL, cycle_id TEXT, report_json TEXT NOT NULL, PRIMARY KEY (market_date, symbol)
);
CREATE TABLE IF NOT EXISTS predictions (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, cycle_id TEXT NOT NULL,
  ts TEXT NOT NULL, prediction TEXT NOT NULL, actual TEXT, UNIQUE (cycle_id)
);
CREATE TABLE IF NOT EXISTS position_stops (
  experiment_id INTEGER NOT NULL, symbol TEXT NOT NULL, stop_price REAL NOT NULL, set_at TEXT NOT NULL,
  basis TEXT NOT NULL, PRIMARY KEY (experiment_id, symbol)
);
CREATE TABLE IF NOT EXISTS position_holds (
  experiment_id INTEGER NOT NULL, symbol TEXT NOT NULL, hold_days INTEGER NOT NULL, hold_until TEXT NOT NULL,
  target REAL, set_at TEXT NOT NULL, basis TEXT NOT NULL, PRIMARY KEY (experiment_id, symbol)
);
CREATE TABLE IF NOT EXISTS transfers (
  id INTEGER PRIMARY KEY, experiment_id INTEGER NOT NULL, ts TEXT NOT NULL, symbol TEXT NOT NULL,
  qty REAL NOT NULL, price REAL NOT NULL, value REAL NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS job_timings (
  id INTEGER PRIMARY KEY, job TEXT NOT NULL, started_at TEXT NOT NULL, duration_s REAL NOT NULL,
  ok INTEGER NOT NULL, params_json TEXT
);
CREATE TABLE IF NOT EXISTS daily_wraps (
  id INTEGER PRIMARY KEY, market_date TEXT NOT NULL, created_at TEXT NOT NULL, wrap_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS crypto_reports (
  id INTEGER PRIMARY KEY, market_date TEXT NOT NULL, created_at TEXT NOT NULL, report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS buzz_reports (
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, report_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_harvest (
  day TEXT PRIMARY KEY, processed_at TEXT NOT NULL, stats_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_coin_data (
  day TEXT NOT NULL, symbol TEXT NOT NULL, data_json TEXT NOT NULL, PRIMARY KEY (day, symbol)
);
CREATE TABLE IF NOT EXISTS daily_deep_reads (
  day TEXT NOT NULL, symbol TEXT NOT NULL, read_at TEXT NOT NULL, read_json TEXT NOT NULL, PRIMARY KEY (day, symbol)
);
CREATE TABLE IF NOT EXISTS memory_notes (
  id INTEGER PRIMARY KEY, market_date TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL,
  kind TEXT NOT NULL, text TEXT NOT NULL, data_json TEXT, created_at TEXT NOT NULL, cycle_id TEXT
);
"""

V2_INDEXES = """
CREATE INDEX IF NOT EXISTS ix_snap_exp_ts ON portfolio_snapshots(experiment_id, ts);
CREATE INDEX IF NOT EXISTS ix_bsnap_exp_ts ON benchmark_snapshots(experiment_id, name, ts);
CREATE INDEX IF NOT EXISTS ix_orders_exp ON orders(experiment_id, ts);
CREATE INDEX IF NOT EXISTS ix_lots_exp ON lots(experiment_id, symbol);
CREATE INDEX IF NOT EXISTS ix_cash_exp ON cash_ledger(experiment_id);
CREATE INDEX IF NOT EXISTS ix_memory ON memory_notes(scope, key, market_date);
CREATE INDEX IF NOT EXISTS ix_timings ON job_timings(job, id);
"""

ADDED_COLUMNS = {
    "experiments": {"focus": "TEXT"},
    "events": {"experiment_id": "INTEGER"},
    "cycles": {"experiment_id": "INTEGER", "trigger": "TEXT", "plan_json": "TEXT"},
    "model_runs": {"experiment_id": "INTEGER", "tokens_in": "INTEGER", "tokens_out": "INTEGER", "num_ctx": "INTEGER"},
    "decisions": {
        "experiment_id": "INTEGER", "plan_version_id": "INTEGER", "proposed_action": "TEXT",
        "plain_english": "TEXT", "proposal_json": "TEXT", "verdict_json": "TEXT",
        "rules_json": "TEXT", "order_id": "INTEGER",
    },
    "orders": {
        "experiment_id": "INTEGER", "plan_version_id": "INTEGER", "decision_id": "INTEGER",
        "trigger": "TEXT", "quote_price": "REAL", "quote_ts": "TEXT", "cost_bps": "REAL",
        "realized_pnl": "REAL", "filled_at": "TEXT", "settles_on": "TEXT", "checks_json": "TEXT",
        "order_type": "TEXT", "limit_price": "REAL", "stop_price": "REAL", "trail_pct": "REAL",
        "time_in_force": "TEXT", "expires_on": "TEXT", "peak_price": "REAL", "requested_amount": "REAL",
        "requested_qty": "REAL", "triggered_at": "TEXT",
    },
}


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(config.db_path(), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


@contextmanager
def session():
    """Locked connection that commits on success and rolls back on error."""
    with lock:
        con = connect()
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def event(con: sqlite3.Connection, level: str, kind: str, message: str,
          details: dict | None = None, experiment_id: int | None = None) -> None:
    con.execute(
        "INSERT INTO events(ts,level,kind,message,details,experiment_id) VALUES(?,?,?,?,?,?)",
        (config.now_iso(), level, kind, message,
         json.dumps(details or {}, separators=(",", ":"), default=str), experiment_id),
    )


def init_db() -> None:
    with session() as con:
        con.executescript(V1_TABLES)
        con.executescript(V2_TABLES)
        for table, columns in ADDED_COLUMNS.items():
            existing = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
            for name, kind in columns.items():
                if name not in existing:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        con.executescript(V2_INDEXES)
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            _adopt_legacy_rows(con)
            con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def _adopt_legacy_rows(con: sqlite3.Connection) -> None:
    """Assign every v1 row to an archived legacy experiment. Deletes nothing."""
    counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("cycles", "decisions", "orders", "equity", "model_runs")}
    if not any(counts.values()):
        return
    old = config.cfg()
    capital = float(old.get("starting_capital", 100.0))
    now = config.now_iso()
    cur = con.execute(
        "INSERT INTO experiments(name,created_at,archived_at,status,account_mode,starting_cash,"
        "starting_equity,target_value,target_date,notes) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("Legacy test ledger (pre-v2)", now, now, "archived", "cash", capital, capital,
         old.get("monthly_goal"), None, "Rows created by the v1 app before the v2 migration."),
    )
    exp_id = cur.lastrowid
    for table in ("events", "cycles", "model_runs", "decisions", "orders"):
        con.execute(f"UPDATE {table} SET experiment_id=? WHERE experiment_id IS NULL", (exp_id,))
    con.execute(
        "INSERT INTO portfolio_snapshots(experiment_id,ts,cash,settled_cash,positions_value,cost_basis,equity,source) "
        "SELECT ?, ts, cash, cash, positions_value, positions_value, total, 'legacy' FROM equity ORDER BY id",
        (exp_id,),
    )
    con.execute(
        "INSERT INTO experiment_events(experiment_id,ts,actor,action,before_json,after_json) VALUES(?,?,?,?,?,?)",
        (exp_id, now, "system", "migrated_v1", None, json.dumps(counts)),
    )
    event(con, "INFO", "MIGRATION", "Upgraded database to v2; v1 rows kept in the archived legacy experiment",
          counts, exp_id)


def row(con: sqlite3.Connection, sql: str, args: tuple = ()) -> dict | None:
    r = con.execute(sql, args).fetchone()
    return dict(r) if r else None


def rows(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in con.execute(sql, args)]
