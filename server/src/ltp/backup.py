"""Timestamped backups of the live database and the generated question bank."""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_KEEP = 30
_ATTEMPTS = 3
_NAME = re.compile(r"ltp_\d{8}T\d{6}Z\.zip")


def create_backup(db_path: Path, extra_bank_dir: Path, dest: Path, now: datetime,
                  keep: int = DEFAULT_KEEP) -> Path:
    """Write one zip into `dest` and drop all but the newest `keep` backups. Safe while the
    daemon is running. The zip only gets its final name once it is complete."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    if not db_path.is_file():
        raise FileNotFoundError(f"database not found: {db_path}")
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"ltp_{now.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}.zip"
    with tempfile.TemporaryDirectory(prefix=".partial-", dir=dest) as tmp:
        snapshot = Path(tmp) / "ltp.db"
        _snapshot(db_path, snapshot)
        archive = Path(tmp) / target.name
        for attempt in range(_ATTEMPTS):
            try:
                _write_archive(archive, snapshot, extra_bank_dir)
                break
            except FileNotFoundError:  # the daemon moved a question file; list them again
                if attempt == _ATTEMPTS - 1:
                    raise
        os.replace(archive, target)
    for old in sorted(p for p in dest.iterdir() if _NAME.fullmatch(p.name))[:-keep]:
        old.unlink()
    return target


def _write_archive(archive: Path, snapshot: Path, extra_bank_dir: Path) -> None:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(snapshot, "ltp.db")
        if extra_bank_dir.is_dir():
            for path in sorted(p for p in extra_bank_dir.rglob("*") if p.is_file()):
                z.write(path, f"bank_extra/{path.relative_to(extra_bank_dir).as_posix()}")


def _snapshot(source: Path, copy: Path) -> None:
    """Consistent copy through SQLite's backup API (a plain file copy would miss the WAL)."""
    with closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(copy)) as dst:
        src.backup(dst)
        result = dst.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise sqlite3.DatabaseError(f"backup failed its integrity check: {result}")
