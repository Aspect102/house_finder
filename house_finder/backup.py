"""Consistent SQLite backups with simple retention."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.engine import make_url

from .config import get_settings


def default_db_path() -> str:
    """Filesystem path of the configured SQLite database."""
    return make_url(get_settings().database_url).database or ""


def backup_database(db_path: str, dest_dir: Path, *, keep: int = 14) -> Path:
    """Write a consistent copy of ``db_path`` into ``dest_dir``.

    Uses SQLite's online backup API (safe while the app is running) and
    prunes older copies, keeping the most recent ``keep``.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = dest_dir / f"{Path(db_path).stem}-{stamp}.db"
    source = sqlite3.connect(db_path)
    try:
        target = sqlite3.connect(str(dest))
        try:
            with target:
                source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    if keep > 0:
        backups = sorted(dest_dir.glob(f"{Path(db_path).stem}-*.db"))
        for old in backups[:-keep]:
            old.unlink()
    return dest
