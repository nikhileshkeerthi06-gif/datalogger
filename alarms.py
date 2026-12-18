# ruff: noqa
"""Alarm module: watches the readings table and sends emails.

It raises an alarm for
  HIGH     temperature above the high limit
  LOW      temperature below the low limit
  FAULT    no valid reading (sensor open, module unreachable, ...)
  NO_DATA  readings stopped arriving (power loss, logger stopped, Pi frozen)
and sends a "back to normal" email when each one clears.

Anti-nuisance rules: a condition must last ALARM_DELAY_S seconds before it counts,
it clears only after the value has been back inside the limit (minus a small
hysteresis) for ALARM_CLEAR_DELAY_S seconds, and a reminder is sent while an alarm
stays active, unless someone has acknowledged it on the website. Emails that cannot
be sent (no internet) wait in an `outbox` table and are retried, so no alert is lost.

Settings saved by the supervisor on the website (table `settings`) override .env and
are re-read every few seconds in live mode, so no restart is needed.

    python alarms.py --replay --db data/test.db --low 44 --high 56   # test on fake data
    python alarms.py --test-email                                    # check SMTP settings
    python alarms.py --live --db data/logger.db                      # run for real
"""

import argparse
import dataclasses
import signal
import smtplib
import sqlite3
import ssl
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import settings_store
from logger import batch_of

TZ = ZoneInfo(config.TIMEZONE)

SCHEMA = """
CREATE TABLE IF NOT EXISTS alarm_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT    NOT NULL,       -- HIGH, LOW, FAULT, NO_DATA
    start_ts   INTEGER NOT NULL,       -- when the condition began
    end_ts     INTEGER,                -- NULL while the alarm is still active
    limit_c    REAL,
    extreme_c  REAL,                   -- highest value (HIGH) or lowest value (LOW)
    detail     TEXT,
    ack_ts     INTEGER,                -- when it was acknowledged (NULL = not yet)
    ack_by     TEXT                    -- role that acknowledged it
);
CREATE TABLE IF NOT EXISTS outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    created_ts INTEGER NOT NULL,
    subject    TEXT    NOT NULL,
    body       TEXT    NOT NULL,
    sent_ts    INTEGER,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS monitor_state (key TEXT PRIMARY KEY, value TEXT);
"""


# ---- settings ---------------------------------------------------------------
@dataclass
class Settings:
    low: float | None = None
    high: float | None = None
    delay_s: int = 10  # condition must last this long before an alarm
    clear_delay_s: int = 10  # must be back to normal this long before it clears
    hysteresis_c: float = 1.0  # extra margin needed to clear
    repeat_s: int = 1800  # reminder interval while active (0 = never)
    fault_delay_s: int = 10  # no valid reading for this long = FAULT alarm
    no_data_s: int = 30  # no new rows for this long = NO_DATA alarm
    site: str = "Data Logger"
    send_clear: bool = True  # send a "back to normal" email when an alarm clears
    email_on: bool = True  # False: alarms are logged but no email is queued

    @classmethod
    def from_config(cls):
        return cls(
            config.ALARM_LOW_C,
            config.ALARM_HIGH_C,
            config.ALARM_DELAY_S,
            config.ALARM_CLEAR_DELAY_S,
            config.ALARM_HYSTERESIS_C,
            config.ALARM_REPEAT_MIN * 60,
            config.FAULT_DELAY_S,
            config.NO_DATA_S,
            config.SITE_NAME,
            send_clear=config.ALARM_SEND_CLEAR,
        )


def with_overrides(base, overrides):
    """A copy of `base` with the settings the supervisor saved on the website."""
    changes = {}
    for key, attr in (
        ("low", "low"),
        ("high", "high"),
        ("hysteresis", "hysteresis_c"),
        ("alarmDelaySec", "delay_s"),
        ("clearDelaySec", "clear_delay_s"),
        ("emailOn", "email_on"),
    ):
        if key in overrides:
            changes[attr] = overrides[key]
    if "repeatMin" in overrides:
        changes["repeat_s"] = overrides["repeatMin"] * 60
    return dataclasses.replace(base, **changes)


# ---- small helpers ----------------------------------------------------------
def fmt(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S")


def dur(seconds):
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    parts = ([f"{h} h"] if h else []) + ([f"{m} min"] if m else []) + [f"{s} s"]
    return " ".join(parts)


def ensure_schema(db):
    """Create the tables, and add the acknowledge columns to an older alarm_log."""
    db.executescript(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(alarm_log)")}
    for name, kind in (("ack_ts", "INTEGER"), ("ack_by", "TEXT")):
        if name not in columns:
            db.execute(f"ALTER TABLE alarm_log ADD COLUMN {name} {kind}")
    settings_store.ensure_table(db)
    db.commit()


# ---- email ------------------------------------------------------------------
class Mailer:
    """Sends the emails waiting in the outbox. dry_run writes text files instead."""

    def __init__(self, dry_run=False, outbox_dir=None):
        self.dry_run = dry_run
        self.outbox_dir = Path(outbox_dir or config.OUTBOX_DIR)

    @staticmethod
    def smtp_ready():
        return bool(
            config.SMTP_USER and config.SMTP_PASSWORD and config.ALERT_RECIPIENTS
        )

    def _send_smtp(self, subject, body):
        if not self.smtp_ready():
            raise RuntimeError(
                "email is not configured: set SMTP_USER, SMTP_PASSWORD and ALERT_RECIPIENTS in .env"
            )
        msg = EmailMessage()
        msg["From"] = config.SMTP_USER
        msg["To"] = ", ".join(config.ALERT_RECIPIENTS)
        msg["Subject"] = subject
        msg.set_content(body)
        ctx = ssl.create_default_context()
        if config.SMTP_PORT == 465:
            with smtplib.SMTP_SSL(
                config.SMTP_HOST, config.SMTP_PORT, context=ctx, timeout=20
            ) as s:
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                s.send_message(msg)
        else:
            with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20) as s:
                s.starttls(context=ctx)
                s.login(config.SMTP_USER, config.SMTP_PASSWORD)
                s.send_message(msg)

    def _send_file(self, mail_id, subject, body):
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        (self.outbox_dir / f"{mail_id:04d}.txt").write_text(
            f"Subject: {subject}\n\n{body}\n", encoding="utf-8"
        )
        print(f"  [email, dry run] {subject}")

    def deliver(self, mail_id, subject, body):
        if self.dry_run:
            self._send_file(mail_id, subject, body)
        else:
            self._send_smtp(subject, body)

    def flush(self, db, now=None):
        """Try to send everything unsent, oldest first. Returns True if all went out."""
        now = int(now or time.time())
        rows = db.execute(
            "SELECT id, subject, body FROM outbox WHERE sent_ts IS NULL ORDER BY id LIMIT 50"
        ).fetchall()
        for mail_id, subject, body in rows:
            try:
                self.deliver(mail_id, subject, body)
            except (
                OSError,
                RuntimeError,
                ValueError,
                smtplib.SMTPException,
            ) as e:  # keep it queued
                db.execute(
                    "UPDATE outbox SET attempts=attempts+1, last_error=? WHERE id=?",
                    (str(e)[:200], mail_id),
                )
                db.commit()
                return False
            db.execute(
                "UPDATE outbox SET sent_ts=?, attempts=attempts+1, last_error=NULL WHERE id=?",
                (now, mail_id),
            )
            db.commit()
        return True


# ---- the alarm logic --------------------------------------------------------
class Channel:
    """State of one alarm type (HIGH, LOW, FAULT or NO_DATA)."""

    def __init__(self, kind):
        self.kind = kind
        self.active = False
        self.alarm_id = None
        self.start_ts = None
        self.extreme = None
        self.last_notify = 0
        self.status = ""
        self.reset_counters()

    def reset_counters(self):
        self.cond_since = None  # when the current bad stretch began
        self.ok_since = None  # when the current good stretch began (while active)


class Monitor:
    def __init__(self, db, settings):
        self.db, self.s = db, settings
        ensure_schema(db)
        self.ch = {k: Channel(k) for k in ("HIGH", "LOW", "FAULT", "NO_DATA")}
        self.prev_ts = None
        self._restore_open_alarms()

    # -- storage
    def _restore_open_alarms(self):
        rows = self.db.execute(
            "SELECT id, kind, start_ts, extreme_c, detail FROM alarm_log WHERE end_ts IS NULL"
        ).fetchall()
        for alarm_id, kind, start, extreme, detail in rows:
            c = self.ch.get(kind)
            if c:
                c.active, c.alarm_id, c.start_ts = True, alarm_id, start
                c.extreme, c.status, c.last_notify = (
                    extreme,
                    detail or "",
                    int(time.time()),
                )

    def _queue(self, ts, subject, lines):
        if not self.s.email_on:  # the supervisor switched email off
            return
        self.db.execute(
            "INSERT INTO outbox (created_ts, subject, body) VALUES (?,?,?)",
            (ts, f"[{self.s.site}] {subject}", "\n".join(lines)),
        )
        self.db.commit()

    def _acknowledged(self, c):
        """True if someone acknowledged this alarm on the website."""
        row = self.db.execute(
            "SELECT ack_ts FROM alarm_log WHERE id=?", (c.alarm_id,)
        ).fetchone()
        return bool(row and row[0] is not None)

    # -- raising and clearing
    def _limit(self, kind):
        return self.s.high if kind == "HIGH" else self.s.low if kind == "LOW" else None

    def _facts(self, c, ts, value):
        lines = [f"Condition began : {fmt(c.start_ts)}"]
        if value is not None:
            lines.append(f"Current value   : {value:.1f} C")
        limit = self._limit(c.kind)
        if limit is not None:
            lines.append(f"Limit           : {limit:.1f} C")
        if c.status:
            lines.append(f"Status          : {c.status}")
        batch, bdate = batch_of(datetime.fromtimestamp(ts, TZ))
        lines.append(f"Batch           : {batch} ({bdate.isoformat()})")
        return lines

    def _label(self, c):
        return {
            "HIGH": "HIGH temperature",
            "LOW": "LOW temperature",
            "FAULT": "sensor / communication fault",
            "NO_DATA": "no data from the logger",
        }[c.kind]

    def _activate(self, c, ts, value, status):
        c.active, c.start_ts, c.last_notify, c.ok_since = True, c.cond_since, ts, None
        c.extreme = value if c.kind in ("HIGH", "LOW") else None
        c.status = status if c.kind == "FAULT" else ""
        cur = self.db.execute(
            "INSERT INTO alarm_log (kind, start_ts, limit_c, extreme_c, detail) VALUES (?,?,?,?,?)",
            (c.kind, c.start_ts, self._limit(c.kind), c.extreme, c.status or None),
        )
        c.alarm_id = cur.lastrowid
        self.db.commit()
        head = f"ALARM: {self._label(c)}"
        subject = head
        if value is not None and c.kind in ("HIGH", "LOW"):
            subject += f" {value:.1f} C (limit {self._limit(c.kind):.1f} C)"
        if c.kind == "FAULT":
            subject += f" ({status})"
        self._queue(ts, subject, [head, "", *self._facts(c, ts, value)])

    def _clear(self, c, ts):
        end = c.ok_since if c.ok_since is not None else ts
        self.db.execute(
            "UPDATE alarm_log SET end_ts=?, extreme_c=? WHERE id=?",
            (end, c.extreme, c.alarm_id),
        )
        self.db.commit()
        lines = [
            f"Back to normal: {self._label(c)}",
            "",
            f"Began    : {fmt(c.start_ts)}",
            f"Ended    : {fmt(end)}",
            f"Duration : {dur(end - c.start_ts)}",
        ]
        if c.kind == "HIGH":
            lines.append(f"Peak     : {c.extreme:.1f} C (limit {self.s.high:.1f} C)")
        if c.kind == "LOW":
            lines.append(f"Lowest   : {c.extreme:.1f} C (limit {self.s.low:.1f} C)")
        if self.s.send_clear:
            self._queue(ts, f"Back to normal: {self._label(c)}", lines)
        c.active, c.alarm_id = False, None
        c.reset_counters()

    def _remind(self, c, ts, value):
        c.last_notify = ts
        lines = [f"STILL ACTIVE: {self._label(c)}", "", *self._facts(c, ts, value)]
        lines.append(f"Active for      : {dur(ts - c.start_ts)}")
        self._queue(ts, f"STILL ACTIVE: {self._label(c)}", lines)

    def _step(self, c, ts, breach, holding, value, status):
        s = self.s
        if c.active:
            if value is not None and c.kind == "HIGH":
                c.extreme = max(c.extreme if c.extreme is not None else value, value)
            if value is not None and c.kind == "LOW":
                c.extreme = min(c.extreme if c.extreme is not None else value, value)
            if holding:
                c.ok_since = None
                if s.repeat_s and ts - c.last_notify >= s.repeat_s:
                    if self._acknowledged(c):
                        c.last_notify = (
                            ts  # acknowledged: no reminder, check again later
                        )
                    else:
                        self._remind(c, ts, value)
            else:
                if c.ok_since is None:
                    c.ok_since = ts
                if ts - c.ok_since + 1 >= s.clear_delay_s:
                    self._clear(c, ts)
        else:
            if breach:
                if c.cond_since is None:
                    c.cond_since = ts
                delay = s.fault_delay_s if c.kind == "FAULT" else s.delay_s
                if ts - c.cond_since + 1 >= delay:
                    self._activate(c, ts, value, status)
            else:
                c.cond_since = None

    # -- feeding data
    def feed(self, ts, temp, status):
        """Process one reading. Call in time order."""
        s = self.s
        if self.prev_ts is not None:
            missing = ts - self.prev_ts - 1
            if missing >= s.no_data_s:
                self._data_resumed(self.prev_ts + 1, ts - 1, ts)
        self.prev_ts = ts

        if s.high is not None:
            self._step(
                self.ch["HIGH"],
                ts,
                temp is not None and temp > s.high,
                temp is None or temp > s.high - s.hysteresis_c,
                temp,
                status,
            )
        if s.low is not None:
            self._step(
                self.ch["LOW"],
                ts,
                temp is not None and temp < s.low,
                temp is None or temp < s.low + s.hysteresis_c,
                temp,
                status,
            )
        self._step(self.ch["FAULT"], ts, temp is None, temp is None, temp, status)

    def _data_resumed(self, gap_start, gap_end, ts):
        n = gap_end - gap_start + 1
        c = self.ch["NO_DATA"]
        if c.active:  # the live alarm was already raised
            self.db.execute(
                "UPDATE alarm_log SET end_ts=? WHERE id=?", (gap_end, c.alarm_id)
            )
            c.active, c.alarm_id = False, None
        else:  # found afterwards (replay or restart)
            self.db.execute(
                "INSERT INTO alarm_log (kind, start_ts, end_ts, detail) VALUES ('NO_DATA', ?, ?, ?)",
                (gap_start, gap_end, "power loss or logger stopped"),
            )
        self.db.commit()
        for ch in self.ch.values():  # the gap breaks continuity
            ch.reset_counters()
        self._queue(
            ts,
            f"Data resumed after {dur(n)} without readings",
            [
                "Readings are arriving again.",
                "",
                f"No data from : {fmt(gap_start)}",
                f"No data until: {fmt(gap_end)}",
                f"Missing      : {dur(n)}",
                "Likely cause : power loss, logger restart or a frozen Raspberry Pi.",
                "Readings during this time were NOT recorded.",
            ],
        )

    def check_stale(self, now):
        """Live mode: raise NO_DATA while readings have stopped arriving."""
        c = self.ch["NO_DATA"]
        if self.prev_ts is None or c.active:
            return
        silent = now - self.prev_ts
        if silent > self.s.no_data_s:
            c.cond_since = self.prev_ts + 1
            c.active, c.start_ts, c.last_notify, c.status = True, c.cond_since, now, ""
            cur = self.db.execute(
                "INSERT INTO alarm_log (kind, start_ts, detail) VALUES ('NO_DATA', ?, ?)",
                (c.start_ts, "no readings arriving"),
            )
            c.alarm_id = cur.lastrowid
            self.db.commit()
            causes = "Possible causes: power loss, logger stopped, Raspberry Pi frozen or network cable unplugged."
            self._queue(
                now,
                f"ALARM: no data from the logger for {dur(silent)}",
                [
                    "ALARM: no data from the logger",
                    "",
                    f"Last reading : {fmt(self.prev_ts)}",
                    f"Silent for   : {dur(silent)}",
                    causes,
                ],
            )

    # -- state between runs (live mode)
    def save_state(self):
        if self.prev_ts is not None:
            self.db.execute(
                "INSERT OR REPLACE INTO monitor_state VALUES ('last_ts', ?)",
                (str(self.prev_ts),),
            )
            self.db.commit()


# ---- running modes ----------------------------------------------------------
def replay(db_path, settings, outbox_dir=None):
    """Run the alarm logic over ALL stored readings, as if they had just arrived.
    Emails are written as text files, never sent. Alarm tables are rebuilt each time."""
    if Path(db_path).name == "logger.db":
        raise SystemExit(
            "Refusing to replay on logger.db, it holds REAL alarm history. Use data/test.db."
        )
    db = sqlite3.connect(str(db_path))
    ensure_schema(db)
    db.executescript(
        "DELETE FROM alarm_log; DELETE FROM outbox; DELETE FROM monitor_state;"
    )
    db.commit()
    out = Path(outbox_dir or config.OUTBOX_DIR)
    if out.exists():
        for f in out.glob("*.txt"):
            f.unlink()
    mon = Monitor(db, settings)
    readings = db.execute(
        "SELECT ts, temperature, status FROM readings ORDER BY ts"
    ).fetchall()
    for ts, temp, status in readings:
        mon.feed(ts, temp, status)
    Mailer(dry_run=True, outbox_dir=out).flush(db)
    counts = dict(
        db.execute("SELECT kind, COUNT(*) FROM alarm_log GROUP BY kind").fetchall()
    )
    alarm_rows = db.execute(
        "SELECT kind, start_ts, end_ts, limit_c, extreme_c, detail FROM alarm_log ORDER BY start_ts"
    ).fetchall()
    result = {
        "counts": counts,
        "open": db.execute(
            "SELECT COUNT(*) FROM alarm_log WHERE end_ts IS NULL"
        ).fetchone()[0],
        "emails": db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],
        "alarms": alarm_rows,
    }
    db.close()
    return result


def run_live(db_path, settings, dry_run, interval=5):
    if settings.high is None and settings.low is None:
        raise SystemExit(
            "Set ALARM_HIGH_C and/or ALARM_LOW_C in .env (or use --high/--low)."
        )
    stop = {"flag": False}
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.update(flag=True))

    db = sqlite3.connect(str(db_path), timeout=5)
    ensure_schema(db)
    mon = Monitor(db, settings)
    mailer = Mailer(dry_run=dry_run)
    base = settings  # .env / command line values; saved website settings go on top
    base_recipients = list(config.ALERT_RECIPIENTS)
    row = db.execute("SELECT value FROM monitor_state WHERE key='last_ts'").fetchone()
    if row:
        last = int(row[0])
    else:  # first run: start from now, ignore old history
        last = db.execute("SELECT COALESCE(MAX(ts), 0) FROM readings").fetchone()[0]
    mon.prev_ts = last or None
    next_mail = 0
    mode = "dry run" if dry_run else "sending real emails"
    print(
        f"alarms: watching {db_path}  low={settings.low} high={settings.high}  ({mode})"
    )

    while not stop["flag"]:
        # settings saved on the website apply within one cycle, no restart needed
        overrides = settings_store.read_overrides(db)
        mon.s = with_overrides(base, overrides)
        config.ALERT_RECIPIENTS = overrides.get("recipients", base_recipients)
        rows = db.execute(
            "SELECT ts, temperature, status FROM readings WHERE ts > ? ORDER BY ts LIMIT 100000",
            (last,),
        ).fetchall()
        for ts, temp, status in rows:
            mon.feed(ts, temp, status)
            last = ts
        mon.check_stale(int(time.time()))
        mon.save_state()
        now = time.time()
        if now >= next_mail:
            ok = mailer.flush(db, now)
            next_mail = now + (0 if ok else 30)  # wait 30 s after a failure
            if not ok:
                print("alarms: could not send email, will retry", file=sys.stderr)
        for _ in range(interval * 5):
            if stop["flag"]:
                break
            time.sleep(0.2)
    db.close()


def print_replay(result):
    total = sum(result["counts"].values())
    print(f"Alarms found: {total}   emails written: {result['emails']}")
    print(f"Still active at the end of the data: {result['open']}")
    for kind, start, end, _limit, extreme, detail in result["alarms"]:
        ended = fmt(end) if end else "still active"
        extra = f"  extreme {extreme:.1f} C" if extreme is not None else ""
        if detail:
            extra += f"  ({detail})"
        print(f"  {kind:<8} {fmt(start)} -> {ended}{extra}")
    print(f"Email texts are in {config.OUTBOX_DIR}")


def main():
    ap = argparse.ArgumentParser(description="Alarm module")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true", help="test on a fake database")
    mode.add_argument("--live", action="store_true", help="watch the real database")
    mode.add_argument("--test-email", action="store_true", help="send one test email")
    ap.add_argument("--db", default=str(config.DB_PATH))
    ap.add_argument("--low", type=float)
    ap.add_argument("--high", type=float)
    ap.add_argument(
        "--dry-run", action="store_true", help="live mode: write emails to files"
    )
    args = ap.parse_args()

    if args.test_email:
        db = sqlite3.connect(":memory:")
        ensure_schema(db)
        db.execute(
            "INSERT INTO outbox (created_ts, subject, body) VALUES (?,?,?)",
            (
                int(time.time()),
                f"[{config.SITE_NAME}] Test email",
                "If you can read this, email alerts are working.",
            ),
        )
        ok = Mailer().flush(db)
        row = db.execute("SELECT last_error FROM outbox").fetchone()
        print("Test email sent." if ok else f"Test email FAILED: {row[0]}")
        return

    settings = Settings.from_config()
    if args.low is not None:
        settings.low = args.low
    if args.high is not None:
        settings.high = args.high
    if args.replay:
        print_replay(replay(args.db, settings))
    else:
        run_live(args.db, settings, args.dry_run)


if __name__ == "__main__":
    main()
