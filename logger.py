#!/usr/bin/env python3
"""1 s temperature data logger: PPI AIME module (Modbus TCP) -> SQLite.

Run inside the project's virtual environment:
    python logger.py --simulate --db data/sim.db      # fake sensor, no hardware
    python logger.py                                  # real sensor (AIME channel 1)
    python logger.py --simulate --count 5 --db /tmp/t.db   # quick test

What makes it robust:
  * one row per wall-clock second, no drift
  * every second is committed to disk (synchronous=FULL), so a power cut loses
    at most the second in progress
  * every gap (restart, power loss, stall) is written to the `events` table
  * clean shutdown on SIGTERM/Ctrl+C (writes a STOP event, nothing lost)
  * refuses to start twice on the same database (no two writers fighting)
  * waits for the clock to be correct at boot and records clock jumps
  * if the database is briefly unavailable, rows are held in memory and saved
    as soon as it comes back
"""

import argparse
import contextlib
import math
import os
import random
import signal
import sqlite3
import struct
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar

try:  # Linux / Raspberry Pi
    import fcntl

    msvcrt = None
except ImportError:  # Windows
    fcntl = None
    import msvcrt

# ---- settings -------------------------------------------------------------
AIME_IP, AIME_PORT, UNIT_ID = "192.168.1.2", 502, 1
PV_FLOAT_ADDR = 2001  # channel 1, FLOAT32 over 2 registers. Try 2000 if wrong.
MODBUS_TIMEOUT = 0.8  # seconds; must stay well under 1 s
COMMIT_EVERY = 1  # rows per commit (1 = every second)
CLOCK_WAIT_S = 60  # max wait for time sync at start (use 0 once an RTC is fitted)
MAX_PENDING = 7200  # rows kept in memory if the database is unavailable
DEFAULT_DB = Path(__file__).parent / "data" / "logger.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    ts          INTEGER PRIMARY KEY,   -- unix seconds, one row per second
    date        TEXT    NOT NULL,      -- YYYY-MM-DD
    time        TEXT    NOT NULL,      -- HH:MM:SS
    temperature REAL,                  -- degrees C, NULL if no valid reading
    batch       TEXT    NOT NULL,      -- A 06-12, B 12-18, C 18-06
    batch_date  TEXT    NOT NULL,      -- shift date (00:00-05:59 = previous day)
    status      TEXT    NOT NULL       -- OK or an error name
);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        INTEGER NOT NULL,        -- when it was noticed (unix seconds)
    kind      TEXT    NOT NULL,        -- START, STOP, GAP, CLOCK_STEP, LATE, ...
    detail    TEXT,
    gap_start INTEGER,                 -- first missing second (GAP only)
    gap_end   INTEGER                  -- last missing second (GAP only)
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
"""


def fmt(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def log_err(msg):
    print(f"logger: {msg}", file=sys.stderr, flush=True)


def batch_of(dt):
    """Return (batch letter, batch date) for a local datetime."""
    h = dt.hour
    if 6 <= h < 12:
        return "A", dt.date()
    if 12 <= h < 18:
        return "B", dt.date()
    return "C", (dt.date() - timedelta(days=1)) if h < 6 else dt.date()


# ---- sensors --------------------------------------------------------------
class Simulator:
    """Fake sensor so everything can be built and tested without hardware."""

    def read(self):
        t = time.time()
        return round(25 + 3 * math.sin(t / 60) + random.gauss(0, 0.05), 1), "OK"


class DemoCycle:
    """Fake sensor that repeats the same three events every hour (demo / e-mail tests).

    The normal value sits in the middle of the alarm limits (ALARM_LOW_C / ALARM_HIGH_C
    from .env, or 45 / 55 if they are not set). On the clock, every hour:
        minute 10  HIGH   one minute 3 C above the high limit
        minute 30  LOW    one minute 3 C below the low limit
        minute 50  FAULT  one minute with no valid reading (sensor open)
    """

    EVENT_SECONDS = 60
    SCHEDULE: ClassVar[dict[int, str]] = {
        10: "HIGH",
        30: "LOW",
        50: "FAULT",
    }  # minute -> event

    def __init__(self):
        try:
            import config

            low, high = config.ALARM_LOW_C, config.ALARM_HIGH_C
        except (ImportError, OSError, ValueError):
            low = high = None
        self.low = 45.0 if low is None else low
        self.high = 55.0 if high is None else high

    def read(self):
        t = time.time()
        lt = time.localtime(t)
        sec = lt.tm_min * 60 + lt.tm_sec
        for minute, kind in self.SCHEDULE.items():
            if minute * 60 <= sec < minute * 60 + self.EVENT_SECONDS:
                if kind == "HIGH":
                    return round(self.high + 3, 1), "OK"
                if kind == "LOW":
                    return round(self.low - 3, 1), "OK"
                return None, "SENSOR_OPEN"
        mid = (self.low + self.high) / 2
        swing = min(1.5, (self.high - self.low) / 6)
        return round(mid + swing * math.sin(t / 60) + random.gauss(0, 0.05), 1), "OK"


class Aime:
    """Reads channel 1 of the AIME module over Modbus TCP."""

    def __init__(self):
        from pymodbus.client import ModbusTcpClient  # needs pymodbus<3.10

        self.client = ModbusTcpClient(
            AIME_IP, port=AIME_PORT, timeout=MODBUS_TIMEOUT, retries=1
        )

    def read(self):
        try:
            if not self.client.connected and not self.client.connect():
                return None, "NO_CONNECTION"
            rr = self.client.read_input_registers(PV_FLOAT_ADDR, 2, slave=UNIT_ID)
        # Broad on purpose: a driver problem must never stop the logger.
        except Exception:  # noqa: BLE001
            self.client.close()
            return None, "COMM_ERROR"
        if rr.isError():
            return None, "MODBUS_ERROR"
        value = struct.unpack(">f", struct.pack(">HH", *rr.registers))[0]
        if value >= 32767:
            return None, "SENSOR_OPEN"
        if value >= 32752:
            return None, "OVER_RANGE"
        if value <= -32768:
            return None, "UNDER_RANGE"
        return round(value, 1), "OK"


# ---- storage --------------------------------------------------------------
class Store:
    """SQLite writer that never crashes the logger and never loses rows
    just because the database was briefly unavailable."""

    def __init__(self, path):
        self.path = str(path)
        self.db = None
        self.rows, self.events = [], []
        self._last_msg = 0.0
        self.connect()

    def connect(self):
        try:
            db = sqlite3.connect(self.path, timeout=0.5)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")  # durable on power loss
            db.executescript(SCHEMA)
            self.db = db
        except sqlite3.Error as e:
            self.db = None
            self._complain(f"cannot open database: {e}")

    def _complain(self, msg):
        if time.time() - self._last_msg > 60:  # at most once a minute
            log_err(msg)
            self._last_msg = time.time()

    def last_ts(self):
        try:
            return self.db.execute("SELECT MAX(ts) FROM readings").fetchone()[0]
        except (sqlite3.Error, AttributeError):
            return None

    def add_row(self, row):
        self.rows.append(row)
        if len(self.rows) > MAX_PENDING:
            del self.rows[: len(self.rows) - MAX_PENDING]

    def add_event(self, ts, kind, detail="", gap_start=None, gap_end=None):
        self.events.append((ts, kind, detail, gap_start, gap_end))
        log_err(f"{fmt(ts)} {kind} {detail}")

    def flush(self):
        if not self.rows and not self.events:
            return True
        try:
            if self.db is None:
                self.connect()
            if self.db is None:
                return False
            with self.db:  # single transaction, committed on success
                self.db.executemany(
                    "INSERT OR IGNORE INTO readings VALUES (?,?,?,?,?,?,?)", self.rows
                )
                self.db.executemany(
                    "INSERT INTO events (ts, kind, detail, gap_start, gap_end) "
                    "VALUES (?,?,?,?,?)",
                    self.events,
                )
            self.rows.clear()
            self.events.clear()
            return True
        except sqlite3.Error as e:
            self._complain(f"database write failed, holding {len(self.rows)} rows: {e}")
            with contextlib.suppress(sqlite3.Error):
                self.db.close()
            self.db = None
            return False

    def close(self):
        self.flush()
        if self.db is not None:
            self.db.close()


# ---- helpers --------------------------------------------------------------
def acquire_lock(db_path):
    """Allow only one logger per database file (Linux and Windows)."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    path = str(db_path) + ".lock"
    try:
        lock = open(path, "a+")  # noqa: SIM115  (must stay open to hold the lock)
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:  # Windows (lock path not yet tested on real Windows)
            if os.path.getsize(path) == 0:
                lock.write("1")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        log_err("another logger is already writing to this database. Stop it first.")
        sys.exit(3)  # exit code 3: systemd is told not to restart on this
    return lock


def clock_synced():
    """True/False from timedatectl, or None if it cannot be checked."""
    try:
        out = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
        return {"yes": True, "no": False}.get(out)
    except (OSError, subprocess.SubprocessError):
        return None


def wait_for_clock(max_wait, stop):
    deadline = time.monotonic() + max_wait
    state = clock_synced()
    while state is False and time.monotonic() < deadline and not stop["flag"]:
        time.sleep(2)
        state = clock_synced()
    return state


# ---- main loop ------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simulate", action="store_true", help="use fake data")
    ap.add_argument(
        "--demo-cycle",
        action="store_true",
        help="fake data with one HIGH, LOW and FAULT event every hour",
    )
    ap.add_argument("--db", default=str(DEFAULT_DB), help="database file")
    ap.add_argument("--count", type=int, default=0, help="stop after N samples")
    ap.add_argument(
        "--clock-wait",
        type=int,
        default=CLOCK_WAIT_S,
        help="max seconds to wait for time sync at start (0 = don't wait)",
    )
    args = ap.parse_args()

    if args.demo_cycle:
        args.simulate = True
    lock = acquire_lock(args.db)  # keep a reference so the lock stays held
    store = Store(args.db)
    source = (
        DemoCycle() if args.demo_cycle else Simulator() if args.simulate else Aime()
    )

    stop = {"flag": False}

    def request_stop(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    synced = wait_for_clock(args.clock_wait, stop) if args.clock_wait > 0 else None
    store.add_event(
        int(time.time()),
        "START",
        f"logger started (simulate={args.simulate}, clock_synced={synced})",
    )
    if synced is False:
        store.add_event(
            int(time.time()),
            "CLOCK_NOT_SYNCED",
            "time was not synchronised when logging began",
        )

    last_ts = store.last_ts()
    prev_wall, prev_mono = time.time(), time.monotonic()
    first, n = True, 0
    interactive = sys.stdout.isatty()

    while not stop["flag"]:
        # wake exactly on the next whole second (no drift)
        target = math.floor(time.time()) + 1
        time.sleep(max(0.0, target - time.time()))
        if stop["flag"]:
            break

        now_wall, now_mono = time.time(), time.monotonic()
        drift = (now_wall - prev_wall) - (now_mono - prev_mono)
        if abs(drift) > 1.0:
            store.add_event(target, "CLOCK_STEP", f"system clock moved {drift:+.1f} s")
        prev_wall, prev_mono = now_wall, now_mono
        if now_wall - target > 1.0:
            store.add_event(target, "LATE", f"woke {now_wall - target:.1f} s late")

        if last_ts is not None and target <= last_ts:
            continue  # clock went backwards: never overwrite existing rows

        temp, status = source.read()

        if last_ts is not None and target - last_ts > 1:
            missing = target - last_ts - 1
            note = " (logger restart or power loss)" if first else ""
            store.add_event(
                target,
                "GAP",
                f"no data {fmt(last_ts + 1)} to {fmt(target - 1)}, {missing} s{note}",
                last_ts + 1,
                target - 1,
            )
        first = False

        dt = datetime.fromtimestamp(target)
        batch, bdate = batch_of(dt)
        store.add_row(
            (
                target,
                dt.strftime("%Y-%m-%d"),
                dt.strftime("%H:%M:%S"),
                temp,
                batch,
                bdate.isoformat(),
                status,
            )
        )
        last_ts = target
        n += 1
        if n % COMMIT_EVERY == 0:
            store.flush()
        if interactive:
            print(dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S"), temp, batch, status)
        if args.count and n >= args.count:
            break

    store.add_event(int(time.time()), "STOP", "logger stopped cleanly")
    store.close()
    lock.close()


if __name__ == "__main__":
    main()
