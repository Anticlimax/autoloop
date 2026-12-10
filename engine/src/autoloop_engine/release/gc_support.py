"""Shared filesystem and database helpers for release cleanup."""

import fcntl
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def release_lock(releases):
    # Serialize reference publication with destructive release GC.
    fd = os.open(releases, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _safe_resolve(path: Path | str) -> Path:
    raw = Path(path)
    try:
        return raw.resolve()
    except (OSError, RuntimeError):
        return raw


def _append_reason(mapping: dict[Path, list[str]], path: Path, reason: str) -> None:
    items = mapping.setdefault(path, [])
    if reason not in items:
        items.append(reason)


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _has_table(db: sqlite3.Connection, table_name: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        is not None
    )
