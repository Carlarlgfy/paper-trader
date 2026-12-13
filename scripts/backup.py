"""Consistent SQLite backup (includes WAL contents) + config copy; keeps the newest 30.

Run by systemd/thebrain-paper-trader-backup.timer nightly, and by deploy.sh before every deploy.
"""
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
OUT = DATA / "backups"
KEEP = 30


def main(tag: str = "nightly") -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    src = sqlite3.connect(DATA / "paper_trader.sqlite3", timeout=60)
    dest_path = OUT / f"paper_trader-{tag}-{stamp}.sqlite3"
    dst = sqlite3.connect(dest_path)
    src.backup(dst)
    check = dst.execute("PRAGMA integrity_check").fetchone()[0]
    dst.close()
    src.close()
    if (DATA / "config.json").exists():
        shutil.copy(DATA / "config.json", OUT / f"config-{tag}-{stamp}.json")
    for pattern in ("paper_trader-*.sqlite3", "config-*.json"):
        files = sorted(OUT.glob(pattern), key=lambda p: p.stat().st_mtime)
        for old in files[:-KEEP]:
            old.unlink()
    print(f"backup {dest_path.name}: integrity {check}")
    if check != "ok":
        sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "nightly")
