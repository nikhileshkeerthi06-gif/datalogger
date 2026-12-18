"""Maintenance jobs for the logger database: daily backup and 1-year retention.

Examples (run from the project folder, with the venv active):
    python maintenance.py --dry-run          # show what would happen, change nothing
    python maintenance.py                    # back up, then delete data older than 1 year
    python maintenance.py --db data/test.db --keep-days 2 --no-backup

What it does
  1. Backup: a consistent copy of the database (safe while the logger is running),
     one file per day in the backup folder. Only the newest few copies are kept.
  2. Purge: deletes readings, events (and alarm history when it has a numeric time
     column) older than the retention period. The period is counted back from the
     NEWEST reading, not from the computer clock, so a wrong clock cannot wipe data.

Safety checks (nothing is changed when one fails):
  * refuses to delete more than half of the stored time span unless --allow-large
  * refuses to back up when the disk does not have enough free space
  * every backup is checked with SQLite's quick_check before it replaces anything
"""

import argparse
import os
import shutil
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
DAY = 86_400
DEFAULT_DB = os.environ.get("DB_PATH", "data/logger.db")
DEFAULT_KEEP_DAYS = int(os.environ.get("RETENTION_DAYS", "365"))
DEFAULT_BACKUP_DIR = os.environ.get("BACKUP_DIR", "data/backups")
DEFAULT_KEEP_BACKUPS = int(os.environ.get("BACKUP_KEEP", "3"))
MAX_DELETE_FRACTION = 0.5
SPACE_MARGIN = 1.5  # free space must be at least this times the database size
MIN_FREE_BYTES = 100 * 1024 * 1024


class MaintenanceError(Exception):
    """A safety check stopped the job. Nothing was changed."""


# ---------------------------------------------------------------- helpers
def _connect(path) -> sqlite3.Connection:
    if not Path(path).is_file():
        raise MaintenanceError(f"Database not found: {path}")
    con = sqlite3.connect(str(path), timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def _tables(con) -> set:
    return {
        row[0]
        for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _columns(con, table) -> list:
    return [row[1] for row in con.execute(f'PRAGMA table_info("{table}")')]


def _time_column(con, table, candidates):
    """First candidate column that holds integer unix seconds, or None."""
    columns = _columns(con, table)
    for name in candidates:
        if name not in columns:
            continue
        sample = con.execute(
            f'SELECT typeof("{name}") FROM "{table}" WHERE "{name}" IS NOT NULL LIMIT 1'
        ).fetchone()
        if sample is None or sample[0] == "integer":
            return name
    return None


def _targets(con) -> list:
    """(table, time column) pairs to purge. The readings table always comes first."""
    tables = _tables(con)
    if "readings" not in tables:
        raise MaintenanceError("The database has no 'readings' table.")
    first = _columns(con, "readings")[0]
    column = _time_column(con, "readings", [first])
    if column is None:
        raise MaintenanceError("The first column of 'readings' is not a unix time.")
    found = [("readings", column)]
    for table, candidates in (
        ("events", ["ts"]),
        ("alarm_log", ["start_ts"]),  # the table alarms.py really creates
        ("outbox", ["created_ts"]),  # old email texts, sent or not
        ("alarms", ["start_ts", "ts", "started_ts"]),  # kept for older databases
    ):
        if table in tables:
            name = _time_column(con, table, candidates)
            if name:
                found.append((table, name))
    return found


def _delete_older(con, table, column, cutoff) -> int:
    """Delete rows older than cutoff one day at a time, so the logger is never blocked long."""
    deleted = 0
    while True:
        oldest = con.execute(f'SELECT MIN("{column}") FROM "{table}"').fetchone()[0]
        if oldest is None or oldest >= cutoff:
            return deleted
        upper = min(oldest + DAY, cutoff)
        cur = con.execute(
            f'DELETE FROM "{table}" WHERE "{column}" >= ? AND "{column}" < ?',
            (oldest, upper),
        )
        con.commit()
        deleted += cur.rowcount


# ------------------------------------------------------------------ purge
def purge(
    db, keep_days=DEFAULT_KEEP_DAYS, dry_run=False, allow_large=False, now=None
) -> dict:
    """Delete data older than keep_days. Returns what was (or would be) deleted."""
    if keep_days < 1:
        raise MaintenanceError("keep_days must be at least 1.")
    con = _connect(db)
    try:
        targets = _targets(con)
        table, column = targets[0]
        oldest, newest = con.execute(
            f'SELECT MIN("{column}"), MAX("{column}") FROM "{table}"'
        ).fetchone()
        if newest is None:
            return {"cutoff": None, "deleted": {}, "dry_run": dry_run}
        reference = min(now if now is not None else time.time(), newest)
        cutoff = int(reference - keep_days * DAY)

        span = max(newest - oldest, 1)
        fraction = max(cutoff - oldest, 0) / span
        if fraction > MAX_DELETE_FRACTION and not allow_large:
            raise MaintenanceError(
                f"this would delete {fraction:.0%} of the stored data "
                f"(keep_days={keep_days}). Use --allow-large if that is really intended."
            )

        if dry_run:
            counts = {
                t: con.execute(
                    f'SELECT COUNT(*) FROM "{t}" WHERE "{c}" < ?', (cutoff,)
                ).fetchone()[0]
                for t, c in targets
            }
            return {"cutoff": cutoff, "deleted": counts, "dry_run": True}

        deleted = {t: _delete_older(con, t, c, cutoff) for t, c in targets}
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        con.execute("PRAGMA optimize")
        return {"cutoff": cutoff, "deleted": deleted, "dry_run": False}
    finally:
        con.close()


# ----------------------------------------------------------------- backup
def backup(
    db,
    backup_dir=DEFAULT_BACKUP_DIR,
    keep=DEFAULT_KEEP_BACKUPS,
    force=False,
    today=None,
) -> dict:
    """Make today's backup copy (once per day) and delete the oldest copies."""
    source = Path(db)
    if not source.is_file():
        raise MaintenanceError(f"Database not found: {db}")
    if keep < 1:
        raise MaintenanceError("keep must be at least 1.")
    folder = Path(backup_dir)
    folder.mkdir(parents=True, exist_ok=True)
    day = (today or date.today()).isoformat()
    target = folder / f"{source.stem}-{day}.db"
    if target.exists() and not force:
        return {"file": str(target), "skipped": True, "size": target.stat().st_size}

    size = sum(p.stat().st_size for p in (source, Path(f"{source}-wal")) if p.exists())
    free = shutil.disk_usage(folder).free
    if free < size * SPACE_MARGIN + MIN_FREE_BYTES:
        raise MaintenanceError(
            f"not enough free disk space for a backup ({free / 1e9:.1f} GB free, "
            f"database is {size / 1e9:.2f} GB). Use --backup-dir on a USB drive."
        )

    temp = folder / f"{target.name}.tmp"
    temp.unlink(missing_ok=True)
    src = _connect(source)
    dst = sqlite3.connect(str(temp))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    check = sqlite3.connect(str(temp))
    try:
        verdict = check.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        check.close()
    if verdict != "ok":
        temp.unlink(missing_ok=True)
        raise MaintenanceError(f"the backup failed its integrity check ({verdict}).")
    os.replace(temp, target)

    for old in sorted(folder.glob(f"{source.stem}-*.db"))[:-keep]:
        old.unlink()
    return {"file": str(target), "skipped": False, "size": target.stat().st_size}


# ------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(
        description="Backup and 1-year retention for the logger database"
    )
    ap.add_argument(
        "--db", default=DEFAULT_DB, help=f"database file (default {DEFAULT_DB})"
    )
    ap.add_argument(
        "--keep-days", type=int, default=DEFAULT_KEEP_DAYS, help="retention in days"
    )
    ap.add_argument("--backup-dir", default=DEFAULT_BACKUP_DIR, help="where backups go")
    ap.add_argument("--keep-backups", type=int, default=DEFAULT_KEEP_BACKUPS)
    ap.add_argument("--no-backup", action="store_true", help="skip the backup")
    ap.add_argument("--no-purge", action="store_true", help="skip deleting old data")
    ap.add_argument("--force-backup", action="store_true", help="redo today's backup")
    ap.add_argument(
        "--allow-large", action="store_true", help="allow deleting over half the data"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="show what would happen, change nothing"
    )
    args = ap.parse_args()

    try:
        if not args.no_backup:
            if args.dry_run:
                print(f"Would back up {args.db} into {args.backup_dir}")
            else:
                result = backup(
                    args.db, args.backup_dir, args.keep_backups, args.force_backup
                )
                state = (
                    "already exists today, skipped" if result["skipped"] else "written"
                )
                print(
                    f"Backup {state}: {result['file']} ({result['size'] / 1e6:.1f} MB)"
                )
        if not args.no_purge:
            result = purge(args.db, args.keep_days, args.dry_run, args.allow_large)
            if result["cutoff"] is None:
                print("No readings stored yet, nothing to delete.")
            else:
                when = time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(result["cutoff"])
                )
                verb = "Would delete" if result["dry_run"] else "Deleted"
                print(f"{verb} data older than {when} (keeping {args.keep_days} days):")
                for table, count in result["deleted"].items():
                    print(f"  {table}: {count:,} rows")
    except MaintenanceError as err:
        sys.exit(f"Stopped, nothing was changed: {err}")


if __name__ == "__main__":
    main()
