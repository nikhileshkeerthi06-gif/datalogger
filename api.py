# ruff: noqa
"""Backend API for the website (FastAPI).

It never changes the readings or events. The only writes are the supervisor's saved
settings (table `settings`) and the acknowledge columns of `alarm_log`, through a
separate connection that SQLite itself restricts to those two tables.

Run (from the project folder, venv active):
    python -m uvicorn api:app --reload                      # laptop, development
    python -m uvicorn api:app --host 0.0.0.0 --port 8000    # Pi, reachable on the LAN

Then open http://127.0.0.1:8000/docs for a page that lists every endpoint.

Login: POST /api/auth/login with {"username", "password"} returns a token. Every other
/api route needs the header "Authorization: Bearer <token>". Only /health is open.
Passwords are set with set_passwords.py (hashes only, in .env).

Endpoints (times in the JSON are unix seconds; report times are local text):
    POST /api/auth/login             username + password -> token and role
    GET /health                      is the API up, is there a database
    GET /api/live                    newest reading, its age, status against the limits
    GET /api/readings?from=&to=      chart data, thinned to max_points, with null at gaps
    GET /api/stats?from=&to=         min / avg / max / counts for a range
    GET /api/batches?date=           min / avg / max of batches A, B, C for one shift day
    GET /api/alarms                  alarm history (and the ones still active)
    POST /api/alarms/{id}/ack        acknowledge one alarm (engineer or supervisor)
    POST /api/alarms/ack-all         acknowledge every open alarm
    GET /api/gaps                    recorded gaps (power loss, restarts, missed samples)
    GET /api/events                  raw events table (START, STOP, GAP, LATE, ...)
    GET /api/system                  module link, clock, disk, retention, logger service
    GET /api/settings                alarm settings in force (.env plus saved changes)
    PUT /api/settings                supervisor only: save limits, delays, email settings
    GET /api/report?from=&to=&format=csv|xlsx|pdf[&batch=A&date=YYYY-MM-DD]   download
    POST /api/report/email           {from, to, format, batch?, recipients?}  e-mail a report
    POST /api/chat                   {message, session_id?}  chatbot answer (from chatbot/)

If the built website exists in web/dist (or WEB_DIR in .env) it is served at "/", so the
Pi needs only one address and one port. Without it, only the API is served.

Optional settings in .env: CORS_ORIGINS (comma separated), WEB_DIR, AIME_MODEL,
CLOCK_SOURCE, RETENTION_DAYS, REPORT_MAX_DAYS, API_MAX_RANGE_DAYS, TOKEN_HOURS.
"""

import math
import os
import shutil
import smtplib
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

import auth
import batch_reports
import config
import exports
import logger
import settings_store
from alarms import ensure_schema as ensure_alarm_schema

# Chatbot (folder `chatbot` next to this file). append, not insert, so this project's own
# modules always win if a name is ever shared. Its package is called `app`.
sys.path.append(str(Path(__file__).parent / "chatbot"))
from app.api.main import router as chat_router  # type: ignore  # noqa: E402

TZ = ZoneInfo(config.TIMEZONE)
STALE_S = 5  # a reading older than this counts as "no data" on the dashboard
MAX_POINTS_LIMIT = 20_000
DAY = 86_400
MAX_RANGE_DAYS = int(os.getenv("API_MAX_RANGE_DAYS", "400"))
REPORT_MAX_DAYS = int(os.getenv("REPORT_MAX_DAYS", "31"))
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "365"))
ROW_COUNT_TTL_S = 300  # counting 30 million rows is slow, so the result is reused
LINK_DOWN = {"NO_CONNECTION", "COMM_ERROR", "MODBUS_ERROR"}
REPORT_TYPES = {
    "csv": "text/csv",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
}
REPORT_EMAIL_MAX_DAYS = int(os.getenv("REPORT_EMAIL_MAX_DAYS", "3"))
REPORT_EMAIL_MAX_ADDRESSES = 5
_email_lock = threading.Lock()  # one report e-mail is built and sent at a time
BATCH_WINDOWS = (("A", 6, 12), ("B", 12, 18), ("C", 18, 30))  # C ends 06:00 next day

_row_counts: dict[str, tuple[float, int]] = {}


def clear_caches() -> None:
    """Forget the cached row count (used by the tests and after a database swap)."""
    _row_counts.clear()


app = FastAPI(title="Data Logger API", version="1.0")
# Must stay above mount_website() at the bottom, or the website mount at "/" would answer first.
# The login check below covers /api/chat too, so no extra Depends is needed.
app.include_router(chat_router, prefix="/api")


@app.middleware("http")
async def require_login(request: Request, call_next):
    """Every /api route needs a valid token, except the login itself."""
    path = request.url.path
    if (
        request.method != "OPTIONS"
        and path.startswith("/api/")
        and path != "/api/auth/login"
    ):
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        data = auth.read_token(token, config.AUTH_SECRET)
        if data is None:
            return JSONResponse({"detail": "Please log in."}, status_code=401)
        request.state.role = data["role"]
    return await call_next(request)


# Added after the login check, so CORS is the outer layer and even 401 answers carry
# the CORS headers the browser needs.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        o.strip()
        for o in os.getenv(
            "CORS_ORIGINS",
            "http://localhost:5173,http://127.0.0.1:5173,"
            "http://localhost:8000,http://127.0.0.1:8000",
        ).split(",")
        if o.strip()
    ],
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["Authorization", "Content-Type"],
    expose_headers=["Content-Disposition"],
)


@app.exception_handler(sqlite3.Error)
def database_error(_request: Request, exc: sqlite3.Error) -> JSONResponse:
    """A locked, missing or unreadable database is a 503, not a crash."""
    return JSONResponse({"detail": f"Database problem: {exc}"}, status_code=503)


# ---------------------------------------------------------------- helpers
@contextmanager
def open_db() -> Iterator[sqlite3.Connection]:
    """Open the logger database read-only, so a website bug can never change data."""
    path = Path(config.DB_PATH)
    if not path.is_file():
        raise HTTPException(503, "No database yet. Start the logger first.")
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


def _only_alarm_tables(action, table, _arg2, _db_name, _source):
    """SQLite authorizer: this connection may change only `settings` and `alarm_log`."""
    writes = (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
    if action in writes and table not in ("settings", "alarm_log"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@contextmanager
def open_db_rw() -> Iterator[sqlite3.Connection]:
    """The one writer: acknowledge columns and saved settings, nothing else."""
    path = Path(config.DB_PATH)
    if not path.is_file():
        raise HTTPException(503, "No database yet. Start the logger first.")
    con = sqlite3.connect(str(path), timeout=5)
    try:
        ensure_alarm_schema(con)  # adds ack columns and the settings table if missing
        con.set_authorizer(_only_alarm_tables)
        yield con
    finally:
        con.close()


def now_ts() -> int:
    return int(time.time())


def time_range(start: float, end: float | None) -> tuple[int, int]:
    """Check a from/to pair (unix seconds). `to` defaults to now."""
    first = int(start)
    last = now_ts() if end is None else int(end)
    if last < first:
        raise HTTPException(400, "'to' must not be earlier than 'from'.")
    if last - first > MAX_RANGE_DAYS * DAY:
        raise HTTPException(400, f"Range too long (maximum {MAX_RANGE_DAYS} days).")
    return first, last


def stats_between(con: sqlite3.Connection, first: int, last: int) -> dict[str, Any]:
    row = con.execute(
        "SELECT COUNT(*), COUNT(temperature), MIN(temperature), AVG(temperature), "
        "MAX(temperature), MIN(ts), MAX(ts) FROM readings WHERE ts BETWEEN ? AND ?",
        (first, last),
    ).fetchone()
    rounded = [None if v is None else round(v, 2) for v in (row[2], row[3], row[4])]
    return {
        "from": first,
        "to": last,
        "rows": row[0],
        "valid": row[1],
        "min": rounded[0],
        "avg": rounded[1],
        "max": rounded[2],
        "firstTs": row[5],
        "lastTs": row[6],
    }


def active_alarms(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Alarms with no end time. The table only exists once alarms.py has run."""
    try:
        rows = con.execute(
            "SELECT id, kind, start_ts, extreme_c, detail FROM alarm_log "
            "WHERE end_ts IS NULL ORDER BY start_ts"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {
            "id": r["id"],
            "type": r["kind"],
            "start": r["start_ts"],
            "peak": r["extreme_c"],
        }
        for r in rows
    ]


def count_rows(con: sqlite3.Connection) -> int:
    key = str(config.DB_PATH)
    cached = _row_counts.get(key)
    if cached and time.time() - cached[0] < ROW_COUNT_TTL_S:
        return cached[1]
    total = con.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
    _row_counts[key] = (time.time(), total)
    return total


def gap_reason(detail: str | None) -> str:
    text = (detail or "").lower()
    return (
        "RESTART_OR_POWER_LOSS" if "restart or power loss" in text else "MISSED_SAMPLES"
    )


def settings_payload(con: sqlite3.Connection, role: str | None) -> dict[str, Any]:
    eff = settings_store.effective(con)
    return {
        "low": eff["low"],
        "high": eff["high"],
        "hysteresis": eff["hysteresis"],
        "alarmDelaySec": eff["alarmDelaySec"],
        "clearDelaySec": eff["clearDelaySec"],
        "repeatMin": eff["repeatMin"],
        "faultDelaySec": config.FAULT_DELAY_S,
        "noDataSec": config.NO_DATA_S,
        "recipients": eff["recipients"],
        "emailOn": eff["emailOn"],
        "emailConfigured": bool(
            config.SMTP_USER and config.SMTP_PASSWORD and eff["recipients"]
        ),
        "site": config.SITE_NAME,
        "timezone": config.TIMEZONE,
        "editable": role == "supervisor",
    }


# -------------------------------------------------------------- endpoints
class LoginBody(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
def login(body: LoginBody, request: Request) -> dict[str, Any]:
    name = body.username.strip().lower()
    key = f"{name}|{request.client.host if request.client else '?'}"
    wait = auth.limiter.blocked_for(key)
    if wait:
        raise HTTPException(429, f"Too many wrong passwords. Try again in {wait} s.")
    if not config.AUTH_SECRET:
        raise HTTPException(503, "Login is not set up. Run set_passwords.py first.")
    stored = {
        "engineer": config.ENGINEER_HASH,
        "supervisor": config.SUPERVISOR_HASH,
    }.get(name, "")
    if not auth.verify_password(body.password, stored):
        auth.limiter.fail(key)
        raise HTTPException(401, "Wrong username or password.")
    auth.limiter.ok(key)
    ttl = int(config.TOKEN_HOURS * 3600)
    return {
        "token": auth.make_token(name, config.AUTH_SECRET, ttl),
        "role": name,
        "expiresIn": ttl,
    }


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "server_time": datetime.now(TZ).isoformat(),
        "database_found": Path(config.DB_PATH).is_file(),
    }


@app.get("/api/live")
def live() -> dict[str, Any]:
    """Newest reading. `status` is OK, HIGH, LOW, FAULT or NO_DATA (reading too old)."""
    with open_db() as con:
        row = con.execute(
            "SELECT ts, temperature, status, batch, batch_date FROM readings "
            "ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        alarms = active_alarms(con)
        eff = settings_store.effective(con)
    limits = {"low": eff["low"], "high": eff["high"]}
    base: dict[str, Any] = {
        "limits": limits,
        "activeAlarms": alarms,
        "serverTime": now_ts(),
    }
    if row is None:
        return {
            **base,
            "ts": None,
            "temp": None,
            "status": "NO_DATA",
            "readingStatus": None,
            "ageSec": None,
            "stale": True,
            "batch": None,
            "batchDate": None,
        }
    age = max(0, now_ts() - row["ts"])
    temp = row["temperature"]
    if age > STALE_S:
        status = "NO_DATA"
    elif temp is None:
        status = "FAULT"
    elif limits["high"] is not None and temp > limits["high"]:
        status = "HIGH"
    elif limits["low"] is not None and temp < limits["low"]:
        status = "LOW"
    else:
        status = "OK"
    return {
        **base,
        "ts": row["ts"],
        "temp": temp,
        "status": status,
        "readingStatus": row["status"],
        "ageSec": age,
        "stale": age > STALE_S,
        "batch": row["batch"],
        "batchDate": row["batch_date"],
    }


@app.get("/api/readings")
def readings(
    from_ts: Annotated[float, Query(alias="from", description="unix seconds")],
    to_ts: Annotated[
        float | None, Query(alias="to", description="unix seconds")
    ] = None,
    max_points: Annotated[int, Query(ge=10, le=MAX_POINTS_LIMIT)] = 2000,
) -> dict[str, Any]:
    """Chart data. Long ranges are averaged into buckets so the browser stays fast.

    `temp` is the bucket average, `tmin` / `tmax` its extremes. A null marks a gap or a
    sensor fault, so the chart draws a break instead of a false straight line."""
    first, last = time_range(from_ts, to_ts)
    step = max(1, math.ceil((last - first + 1) / max_points))
    ts: list[int] = []
    temp: list[float | None] = []
    tmin: list[float | None] = []
    tmax: list[float | None] = []
    with open_db() as con:
        if step == 1:
            rows = con.execute(
                "SELECT ts, temperature FROM readings WHERE ts BETWEEN ? AND ? ORDER BY ts",
                (first, last),
            )
            previous: int | None = None
            for row in rows:
                if previous is not None and row["ts"] - previous > 1:
                    ts.append(
                        previous + 1
                    )  # one null point is enough to break the line
                    temp.append(None)
                    tmin.append(None)
                    tmax.append(None)
                ts.append(row["ts"])
                temp.append(row["temperature"])
                tmin.append(row["temperature"])
                tmax.append(row["temperature"])
                previous = row["ts"]
        else:
            rows = con.execute(
                "SELECT (ts - ?) / ? AS bucket, AVG(temperature), MIN(temperature), "
                "MAX(temperature) FROM readings WHERE ts BETWEEN ? AND ? "
                "GROUP BY bucket ORDER BY bucket",
                (first, step, first, last),
            )
            previous_bucket: int | None = None
            for row in rows:
                bucket = row["bucket"]
                if previous_bucket is not None and bucket > previous_bucket + 1:
                    ts.append(first + (previous_bucket + 1) * step)
                    temp.append(None)
                    tmin.append(None)
                    tmax.append(None)
                ts.append(first + bucket * step)
                average = row[1]
                temp.append(None if average is None else round(average, 2))
                tmin.append(row[2])
                tmax.append(row[3])
                previous_bucket = bucket
    return {
        "from": first,
        "to": last,
        "step": step,
        "ts": ts,
        "temp": temp,
        "tmin": tmin,
        "tmax": tmax,
    }


@app.get("/api/stats")
def stats(
    from_ts: Annotated[float, Query(alias="from")],
    to_ts: Annotated[float | None, Query(alias="to")] = None,
) -> dict[str, Any]:
    """Counts, minimum, average and maximum for a range (the Reports preview)."""
    first, last = time_range(from_ts, to_ts)
    with open_db() as con:
        return stats_between(con, first, last)


@app.get("/api/batches")
def batches(
    batch_date: Annotated[
        str | None, Query(alias="date", description="YYYY-MM-DD")
    ] = None,
) -> dict[str, Any]:
    """Batches A, B, C of one shift day. Default is the current shift day."""
    now_local = datetime.now(TZ)
    if batch_date is None:
        day = logger.batch_of(now_local)[1]
    else:
        try:
            day = date.fromisoformat(batch_date)
        except ValueError:
            raise HTTPException(400, "date must look like 2026-12-09.") from None
    midnight = datetime.combine(day, clock_time(0), tzinfo=TZ)
    now = now_ts()
    result = []
    with open_db() as con:
        for letter, start_hour, end_hour in BATCH_WINDOWS:
            first = int((midnight + timedelta(hours=start_hour)).timestamp())
            last = int((midnight + timedelta(hours=end_hour)).timestamp()) - 1
            state = "Upcoming" if now < first else "Done" if now > last else "Running"
            entry: dict[str, Any] = {
                "id": letter,
                "window": f"{start_hour % 24:02d}:00-{end_hour % 24:02d}:00",
                "state": state,
                "from": first,
                "to": last,
            }
            if state != "Upcoming":
                entry.update(stats_between(con, first, min(now, last)))
            result.append(entry)
    return {"date": day.isoformat(), "batches": result}


@app.get("/api/alarms")
def alarms(
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    active_only: bool = False,
) -> dict[str, Any]:
    """Alarm history written by alarms.py, newest first. `end` is null while active."""
    with open_db() as con:
        try:
            columns = {r[1] for r in con.execute("PRAGMA table_info(alarm_log)")}
            ack = (
                "ack_ts, ack_by"
                if "ack_ts" in columns
                else "NULL AS ack_ts, NULL AS ack_by"
            )
            sql = (
                "SELECT id, kind, start_ts, end_ts, limit_c, extreme_c, detail, "
                f"{ack} FROM alarm_log"
            )
            if active_only:
                sql += " WHERE end_ts IS NULL"
            rows = con.execute(
                sql + " ORDER BY start_ts DESC LIMIT ?", (limit,)
            ).fetchall()
        except sqlite3.OperationalError:  # alarms.py has not created its tables yet
            rows = []
    items = [
        {
            "id": r["id"],
            "type": r["kind"],
            "start": r["start_ts"],
            "end": r["end_ts"],
            "limit": r["limit_c"],
            "peak": r["extreme_c"],
            "detail": r["detail"],
            "active": r["end_ts"] is None,
            "acked": r["ack_ts"] is not None,
            "ackTs": r["ack_ts"],
            "ackBy": r["ack_by"],
        }
        for r in rows
    ]
    return {"alarms": items}


@app.post("/api/alarms/ack-all")
def acknowledge_all(request: Request) -> dict[str, Any]:
    """Acknowledge every alarm nobody has acknowledged yet."""
    with open_db_rw() as con:
        cur = con.execute(
            "UPDATE alarm_log SET ack_ts = ?, ack_by = ? WHERE ack_ts IS NULL",
            (now_ts(), request.state.role),
        )
        con.commit()
    return {"acknowledged": cur.rowcount}


@app.post("/api/alarms/{alarm_id}/ack")
def acknowledge(alarm_id: int, request: Request) -> dict[str, Any]:
    """Acknowledge one alarm. A second acknowledge keeps the first time and name."""
    with open_db_rw() as con:
        row = con.execute(
            "SELECT ack_ts, ack_by FROM alarm_log WHERE id = ?", (alarm_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "No such alarm.")
        if row[0] is None:
            row = (now_ts(), request.state.role)
            con.execute(
                "UPDATE alarm_log SET ack_ts = ?, ack_by = ? WHERE id = ?",
                (row[0], row[1], alarm_id),
            )
            con.commit()
    return {"id": alarm_id, "acked": True, "ackTs": row[0], "ackBy": row[1]}


@app.get("/api/gaps")
def gaps(
    from_ts: Annotated[float | None, Query(alias="from")] = None,
    to_ts: Annotated[float | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """Recorded gaps, newest first. With from/to: only gaps that touch that range."""
    sql = "SELECT id, gap_start, gap_end, detail FROM events WHERE kind = 'GAP' AND gap_start IS NOT NULL"
    params: list[int] = []
    if from_ts is not None:
        sql += " AND gap_end >= ?"
        params.append(int(from_ts))
    if to_ts is not None:
        sql += " AND gap_start <= ?"
        params.append(int(to_ts))
    with open_db() as con:
        rows = con.execute(
            sql + " ORDER BY gap_start DESC LIMIT ?", (*params, limit)
        ).fetchall()
    items = [
        {
            "id": r["id"],
            "start": r["gap_start"],
            "end": r["gap_end"],
            "seconds": r["gap_end"] - r["gap_start"] + 1,
            "reason": gap_reason(r["detail"]),
            "detail": r["detail"],
        }
        for r in rows
    ]
    return {"gaps": items}


@app.get("/api/events")
def events(
    kind: str | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Raw logger events (START, STOP, GAP, LATE, CLOCK_STEP, ...), newest first."""
    sql = "SELECT id, ts, kind, detail, gap_start, gap_end FROM events"
    params: list[Any] = []
    if kind:
        sql += " WHERE kind = ?"
        params.append(kind.upper())
    with open_db() as con:
        rows = con.execute(
            sql + " ORDER BY ts DESC, id DESC LIMIT ?", (*params, limit)
        ).fetchall()
    return {"events": [dict(r) for r in rows]}


@app.get("/api/system")
def system() -> dict[str, Any]:
    """Health of the whole chain: module link, clock, storage, logger service."""
    now = now_ts()
    path = Path(config.DB_PATH)
    with open_db() as con:
        newest = con.execute(
            "SELECT ts, status FROM readings ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        oldest = con.execute("SELECT MIN(ts) FROM readings").fetchone()[0]
        started = con.execute(
            "SELECT ts FROM events WHERE kind = 'START' ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        rows = count_rows(con)
    last_poll = newest["ts"] if newest else None
    running = last_poll is not None and now - last_poll <= STALE_S
    disk = shutil.disk_usage(path.parent)
    size = sum(p.stat().st_size for p in (path, Path(f"{path}-wal")) if p.exists())
    return {
        "module": {
            "model": os.getenv("AIME_MODEL", "PPI AIME"),
            "ip": logger.AIME_IP,
            "port": logger.AIME_PORT,
            "connected": bool(running and newest["status"] not in LINK_DOWN),
            "lastPoll": last_poll,
        },
        "time": {
            "source": os.getenv("CLOCK_SOURCE", "System clock"),
            "synced": logger.clock_synced(),
            "zone": config.TIMEZONE,
        },
        "storage": {
            "diskUsedGb": round(disk.used / 1e9, 1),
            "diskTotalGb": round(disk.total / 1e9, 1),
            "databaseMb": round(size / 1e6, 1),
            "rows": rows,
            "oldest": oldest,
            "retentionDays": RETENTION_DAYS,
        },
        "service": {
            "name": "datalogger",
            "active": running,
            "uptimeSec": now - started["ts"] if running and started else None,
        },
    }


@app.get("/api/settings")
def settings(request: Request) -> dict[str, Any]:
    """Alarm settings in force: .env values plus whatever the supervisor saved."""
    with open_db() as con:
        return settings_payload(con, getattr(request.state, "role", None))


@app.put("/api/settings")
def update_settings(
    request: Request, payload: Annotated[dict[str, Any], Body()]
) -> dict[str, Any]:
    """Supervisor only. alarms.py picks the new values up within a few seconds."""
    role = getattr(request.state, "role", None)
    if role != "supervisor":
        raise HTTPException(403, "Only the supervisor can change settings.")
    try:
        changes = settings_store.clean(payload)
        if not changes:
            raise ValueError("Nothing to change.")
        with open_db() as con:
            merged = settings_store.effective(con)
        merged.update(changes)
        settings_store.check_combo(merged)
    except ValueError as err:
        raise HTTPException(400, str(err)) from None
    with open_db_rw() as con:
        settings_store.write(con, changes, role, now_ts())
    with open_db() as con:
        return settings_payload(con, role)


@app.get("/api/report")
def report(
    file_format: Annotated[str, Query(alias="format")] = "pdf",
    from_text: Annotated[
        str | None, Query(alias="from", description="2026-12-09 06:00")
    ] = None,
    to_text: Annotated[
        str | None, Query(alias="to", description="2026-12-09 12:00")
    ] = None,
    batch: Annotated[str | None, Query(description="A, B, C or All")] = None,
    batch_date: Annotated[
        str | None, Query(alias="date", description="YYYY-MM-DD")
    ] = None,
) -> FileResponse:
    """Build a CSV, Excel or PDF report with exports.py and send it as a download."""
    kind = {"excel": "xlsx"}.get(
        file_format.strip().lower(), file_format.strip().lower()
    )
    if kind not in REPORT_TYPES:
        raise HTTPException(400, "format must be csv, xlsx (or excel) or pdf.")
    letter = None
    if batch and batch.strip().lower() not in {"all", ""}:
        letter = batch.strip()[:1].upper()
        if letter not in {"A", "B", "C"}:
            raise HTTPException(400, "batch must be A, B, C or All.")
    if batch_date:
        try:
            date.fromisoformat(batch_date)
        except ValueError:
            raise HTTPException(400, "date must look like 2026-12-09.") from None
    start = from_text.replace("T", " ") if from_text else None
    end = to_text.replace("T", " ") if to_text else None
    if not (start and end) and not (letter and batch_date):
        raise HTTPException(
            400, "Give both 'from' and 'to', or a batch together with a date."
        )
    if start and end:
        try:
            span = exports.parse_local(end, end=True) - exports.parse_local(start)
        except ValueError as err:
            raise HTTPException(400, str(err)) from None
        if span < 0:
            raise HTTPException(400, "'to' must not be earlier than 'from'.")
        if span > REPORT_MAX_DAYS * DAY:
            raise HTTPException(
                400, f"Report range too long (maximum {REPORT_MAX_DAYS} days)."
            )

    with open_db() as con:
        eff = settings_store.effective(con)
    out = Path(tempfile.mkdtemp(prefix="api_", dir=config.REPORTS_DIR))
    cleanup = BackgroundTask(shutil.rmtree, out, ignore_errors=True)
    try:
        result = exports.build_report(
            config.DB_PATH,
            start,
            end,
            letter,
            batch_date,
            (kind,),
            str(out),
            eff["low"],
            eff["high"],
        )
    except ValueError as err:
        shutil.rmtree(out, ignore_errors=True)
        raise HTTPException(400, str(err)) from None
    except SystemExit as exc:  # exports.py reports problems this way
        shutil.rmtree(out, ignore_errors=True)
        message = str(exc.code)
        raise HTTPException(404 if "No readings" in message else 400, message) from None
    except Exception:
        shutil.rmtree(out, ignore_errors=True)
        raise
    path = Path(result["files"][0])
    return FileResponse(
        path, media_type=REPORT_TYPES[kind], filename=path.name, background=cleanup
    )


@app.post("/api/report/email")
def email_report(
    request: Request, payload: Annotated[dict[str, Any], Body()]
) -> dict[str, Any]:
    """E-mail a CSV, Excel or PDF report (engineer or supervisor).

    Body: {"from": "2026-12-09 06:00", "to": "2026-12-09 12:00", "format": "pdf",
           "batch": "A" (optional), "recipients": "a@x.com, b@y.org" (optional)}
    No recipients given = the alarm recipient list. Sent with batch_reports.py's own
    sender, so alarms.py and the alarm outbox are not involved.
    """
    kind = str(payload.get("format", "pdf")).strip().lower()
    kind = {"excel": "xlsx"}.get(kind, kind)
    if kind not in REPORT_TYPES:
        raise HTTPException(400, "format must be csv, xlsx (or excel) or pdf.")
    start = str(payload.get("from") or "").replace("T", " ").strip()
    end = str(payload.get("to") or "").replace("T", " ").strip()
    if not start or not end:
        raise HTTPException(400, "Give both 'from' and 'to'.")
    try:
        first = exports.parse_local(start)
        last = exports.parse_local(end, end=True)
    except ValueError as err:
        raise HTTPException(400, str(err)) from None
    if last < first:
        raise HTTPException(400, "'to' must not be earlier than 'from'.")
    if last - first > REPORT_EMAIL_MAX_DAYS * DAY:
        raise HTTPException(
            400,
            f"E-mailed reports can cover at most {REPORT_EMAIL_MAX_DAYS} days. "
            "Download longer ones instead.",
        )
    letter = None
    batch = str(payload.get("batch") or "").strip()
    if batch and batch.lower() != "all":
        letter = batch[:1].upper()
        if letter not in {"A", "B", "C"}:
            raise HTTPException(400, "batch must be A, B, C or All.")
    if not (config.SMTP_USER and config.SMTP_PASSWORD):
        raise HTTPException(503, "E-mail is not set up on the server (SMTP in .env).")

    with open_db() as con:
        eff = settings_store.effective(con)
    typed = payload.get("recipients")
    if (isinstance(typed, str) and typed.strip()) or (
        isinstance(typed, list) and typed
    ):
        try:
            recipients = settings_store._recipients(typed)
        except ValueError as err:
            raise HTTPException(400, str(err)) from None
        if len(recipients) > REPORT_EMAIL_MAX_ADDRESSES:
            raise HTTPException(
                400, f"At most {REPORT_EMAIL_MAX_ADDRESSES} addresses per report."
            )
    else:
        recipients = list(eff["recipients"])
    if not recipients:
        raise HTTPException(
            400, "No recipient. Type an address or save one under Alarms."
        )

    if not _email_lock.acquire(blocking=False):
        raise HTTPException(429, "Another report is being sent. Try again in a minute.")
    out = Path(tempfile.mkdtemp(prefix="mail_", dir=config.REPORTS_DIR))
    try:
        job = {
            "name": f"Manual (Batch {letter})" if letter else "Manual",
            "letter": letter or "",
            "batch": letter,
            "start": first,
            "end": last + 1,  # batch_reports treats the end as exclusive
            "shown_end": last,
        }
        try:
            result = batch_reports.make_report(
                config.DB_PATH, job, out, eff["low"], eff["high"], (kind,)
            )
        except (ValueError, RuntimeError) as err:
            raise HTTPException(400, str(err)) from None
        if result is None:
            raise HTTPException(404, "No readings found for that range / batch.")
        try:
            batch_reports.smtp_send(
                batch_reports.compose(job, result, recipients, eff["low"], eff["high"])
            )
        except (OSError, RuntimeError, smtplib.SMTPException) as err:
            raise HTTPException(502, f"Could not send the e-mail: {err}") from None
    finally:
        shutil.rmtree(out, ignore_errors=True)
        _email_lock.release()
    print(f"report e-mailed by {getattr(request.state, 'role', '?')} to {recipients}")
    return {"sent": True, "to": recipients}


# ------------------------------------------------------- built website
def mount_website(target: FastAPI, folder: Path) -> bool:
    """Serve the built front end at "/" when it exists. Call after all API routes."""
    if not (folder / "index.html").is_file():
        return False
    target.mount("/", StaticFiles(directory=folder, html=True), name="website")
    return True


mount_website(app, Path(os.getenv("WEB_DIR", str(config.BASE_DIR / "web" / "dist"))))
