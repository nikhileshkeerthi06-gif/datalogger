# ruff: noqa
"""Emails a report at the end of every batch (A 06-12, B 12-18, C 18-06).

Run it next to the logger, API and alarms (venv active, project folder):
    python batch_reports.py                     # watch the clock, send at each batch end
    python batch_reports.py --test-now          # email a report of the last 10 minutes now
    python batch_reports.py --test-now --dry-run   # build the files, do not email
    python batch_reports.py --show              # list the batches already handled

This file has its own mail sender. It never touches alarms.py or the alarm outbox.
Recipients are the same list as the alarm e-mails (saved on the website, else .env).
Each batch is recorded in data/batch_reports.db, so a batch is never sent twice, and a
batch that ended while this program was off is sent when it starts again (up to 48 h back).

Optional .env settings:
    BATCH_REPORT_DELAY_S=120          wait this long after the batch end before building
    BATCH_REPORT_FORMATS=pdf,csv      any of pdf, csv, xlsx
"""

import argparse
import os
import shutil
import smtplib
import sqlite3
import ssl
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import exports
import settings_store

TZ = ZoneInfo(config.TIMEZONE)
SITE = config.SITE_NAME
DELAY_S = int(os.getenv("BATCH_REPORT_DELAY_S", "120"))
FORMATS = tuple(
    f.strip().lower()
    for f in os.getenv("BATCH_REPORT_FORMATS", "pdf,csv").split(",")
    if f.strip().lower() in ("pdf", "csv", "xlsx")
) or ("pdf", "csv")
CATCHUP_H = 48  # a batch older than this is never sent late
FIRST_RUN_GRACE_S = 900  # on the very first start, only batches that ended <15 min ago
RETRY_S = 120  # wait before trying a failed e-mail again
MAX_MAIL_BYTES = 20 * 1024 * 1024  # Gmail refuses mails above 25 MB
MIME = {
    "pdf": ("application", "pdf"),
    "csv": ("text", "csv"),
    "xlsx": (
        "application",
        "vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
}
STATE_PATH = Path(config.DATA_DIR) / "batch_reports.db"
LAYOUT = (("A", 6, 12), ("B", 12, 18), ("C", 18, 30))  # C ends at 06:00 next day


# ------------------------------------------------------------------ batches
def _at(day: date, hour: int) -> int:
    """Local wall-clock time on `day` (hour may be 24 or more = next day) as epoch seconds."""
    d = day + timedelta(days=hour // 24)
    return int(datetime.combine(d, clock_time(hour % 24), TZ).timestamp())


def windows(now_ts: float) -> list:
    """Batches of the last few days. `end` is the first second AFTER the batch."""
    today = datetime.fromtimestamp(now_ts, TZ).date()
    out = []
    for back in range(4, -1, -1):
        day = today - timedelta(days=back)
        for letter, h0, h1 in LAYOUT:
            out.append(
                {
                    "key": f"{day}-{letter}",
                    "letter": letter,
                    "day": day,
                    "start": _at(day, h0),
                    "end": _at(day, h1),
                }
            )
    return out


def due(now_ts: float) -> list:
    """Batches that ended at least DELAY_S ago and not more than CATCHUP_H ago."""
    return [
        w
        for w in windows(now_ts)
        if w["end"] + DELAY_S <= now_ts and w["end"] > now_ts - CATCHUP_H * 3600
    ]


# -------------------------------------------------------------------- state
def open_state(path=STATE_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10)
    con.execute(
        "CREATE TABLE IF NOT EXISTS batch_report_log ("
        " key TEXT PRIMARY KEY, letter TEXT, start_ts INTEGER, end_ts INTEGER,"
        " sent_ts INTEGER,"  # NULL = waiting, 0 = skipped on purpose
        " attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT)"
    )
    con.commit()
    return con


def baseline(con, now_ts: float) -> int:
    """First start ever: do not mail old batches, only ones that just ended."""
    if con.execute("SELECT COUNT(*) FROM batch_report_log").fetchone()[0]:
        return 0
    skipped = 0
    for w in due(now_ts):
        if w["end"] < now_ts - FIRST_RUN_GRACE_S:
            con.execute(
                "INSERT OR IGNORE INTO batch_report_log "
                "(key, letter, start_ts, end_ts, sent_ts, last_error) VALUES (?,?,?,?,0,?)",
                (w["key"], w["letter"], w["start"], w["end"], "skipped at first start"),
            )
            skipped += 1
    con.commit()
    return skipped


def pending(con, now_ts: float) -> list:
    out = []
    for w in due(now_ts):
        row = con.execute(
            "SELECT sent_ts FROM batch_report_log WHERE key=?", (w["key"],)
        ).fetchone()
        if row is None or row[0] is None:
            out.append(w)
    return out


def record(con, w, error=None, now=None):
    con.execute(
        "INSERT OR IGNORE INTO batch_report_log (key, letter, start_ts, end_ts) VALUES (?,?,?,?)",
        (w["key"], w["letter"], w["start"], w["end"]),
    )
    if error is None:
        con.execute(
            "UPDATE batch_report_log SET sent_ts=?, attempts=attempts+1, last_error=NULL WHERE key=?",
            (int(now or time.time()), w["key"]),
        )
    else:
        con.execute(
            "UPDATE batch_report_log SET attempts=attempts+1, last_error=? WHERE key=?",
            (str(error)[:200], w["key"]),
        )
    con.commit()


# ------------------------------------------------------------------- report
def local_text(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), TZ).strftime(exports.FMT)


def make_report(db_path, w, out_dir, low, high, formats=None):
    """Build the files for one batch. Returns the exports.py result, or None if there is no data."""
    try:
        return exports.build_report(
            db_path,
            local_text(w["start"]),
            local_text(w["end"] - 1),  # last second of the batch
            w.get("batch"),
            None,
            formats or FORMATS,
            str(out_dir),
            low,
            high,
        )
    except SystemExit as exc:
        if "No readings" in str(exc.code):
            return None
        raise RuntimeError(str(exc.code)) from None


def _c(value, ts=None):
    if value is None:
        return "no valid readings"
    return f"{value:.1f} C" + (f" (at {local_text(ts).split(' ')[1]})" if ts else "")


def compose(w, result, recipients, low, high, tag="") -> EmailMessage:
    start, end = local_text(w["start"]), local_text(w.get("shown_end", w["end"]))
    name = w.get("name") or f"Batch {w['letter']}"
    end_short = end[11:16] if end[:10] == start[:10] else end[:16]
    msg = EmailMessage()
    msg["From"] = config.SMTP_USER
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = f"{tag}{SITE} - {name} report, {start[:16]} to {end_short}"
    lines = [f"{SITE}", f"{name}: {start} to {end}", ""]
    if result is None:
        lines += [
            "NO READINGS were recorded in this period.",
            "Check that the logger was running and the sensor module was connected.",
        ]
        msg.set_content("\n".join(lines))
        return msg
    s, info = result["summary"], result["info"]
    highs = sum(1 for r in info["limits"] if r[0] == "HIGH")
    lows = sum(1 for r in info["limits"] if r[0] == "LOW")
    lines += [
        f"Readings: {s['rows']:,} of {s['expected']:,} seconds ({s['coverage']:.2f} %)",
        f"Missing seconds: {s['missing']:,}   Fault seconds: {s['fault_seconds']:,}",
        f"Minimum: {_c(s['min'], s['min_ts'])}",
        f"Maximum: {_c(s['max'], s['max_ts'])}",
        f"Average: {_c(s['avg'])}",
    ]
    if low is not None or high is not None:
        lines.append(
            f"Limits used: low {low} C, high {high} C. "
            f"Out-of-limit periods: {highs} HIGH, {lows} LOW"
        )
    attach, total = list(result["files"]), 0
    total = sum(Path(p).stat().st_size for p in attach)
    dropped = []
    if total > MAX_MAIL_BYTES:  # keep the PDF, drop the big data files
        for p in list(attach):
            if not p.endswith(".pdf"):
                attach.remove(p)
                dropped.append(Path(p).suffix[1:].upper())
    lines += ["", "Attached: " + ", ".join(Path(p).name for p in attach)]
    if dropped:
        lines.append(
            f"{'/'.join(dropped)} left out: too large for e-mail. "
            "Download it from the Reports page."
        )
    lines.append("CSV and Excel hold every second. The PDF shows one line per minute.")
    msg.set_content("\n".join(lines))
    for p in attach:
        kind, sub = MIME[Path(p).suffix[1:].lower()]
        msg.add_attachment(
            Path(p).read_bytes(), maintype=kind, subtype=sub, filename=Path(p).name
        )
    return msg


def smtp_send(msg: EmailMessage):
    """Own sender (the alarm mailer in alarms.py is not used or changed)."""
    if not (config.SMTP_USER and config.SMTP_PASSWORD):
        raise RuntimeError("email is not configured: set SMTP_USER and SMTP_PASSWORD in .env")
    ctx = ssl.create_default_context()
    if config.SMTP_PORT == 465:
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, context=ctx, timeout=60) as s:
            s.login(config.SMTP_USER, config.SMTP_PASSWORD)
            s.send_message(msg)
    else:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=60) as s:
            s.starttls(context=ctx)
            s.login(config.SMTP_USER, config.SMTP_PASSWORD)
            s.send_message(msg)


def read_settings(db_path):
    """(recipients, low, high) in force now: .env, overridden by the website's saved settings."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        eff = settings_store.effective(con)
    finally:
        con.close()
    return eff["recipients"], eff["low"], eff["high"]


def deliver(db_path, w, tag=""):
    """Build, e-mail and clean up one batch report. Raises on any problem."""
    recipients, low, high = read_settings(db_path)
    if not recipients:
        raise RuntimeError("no recipients: save an address on the Alarms page or set ALERT_RECIPIENTS")
    out = Path(tempfile.mkdtemp(prefix="batch_", dir=config.REPORTS_DIR))
    try:
        result = make_report(db_path, w, out, low, high)
        smtp_send(compose(w, result, recipients, low, high, tag))
    finally:
        shutil.rmtree(out, ignore_errors=True)


# --------------------------------------------------------------------- loop
def process(state, now_ts, send, retry_at):
    """Send every batch that is due and not yet sent. `send(w)` raises on failure."""
    for w in pending(state, now_ts):
        if retry_at.get(w["key"], 0) > now_ts:
            continue
        try:
            send(w)
        except Exception as exc:  # keep running, try again later
            record(state, w, error=exc)
            retry_at[w["key"]] = now_ts + RETRY_S
            print(f"batch_reports: {w['key']} not sent: {exc}", file=sys.stderr)
            continue
        record(state, w, now=now_ts)
        print(f"batch_reports: sent Batch {w['letter']} report ({w['key']})")


def run(db_path, catch_up_all=False, interval=30):
    state = open_state()
    if not catch_up_all:
        skipped = baseline(state, time.time())
        if skipped:
            print(f"batch_reports: first start, {skipped} older batch(es) not sent")
    print(
        f"batch_reports: watching the clock for batch ends "
        f"(A 12:00, B 18:00, C 06:00; {config.TIMEZONE}); formats {','.join(FORMATS)}"
    )
    retry_at = {}
    try:
        while True:
            process(state, time.time(), lambda w: deliver(db_path, w), retry_at)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("batch_reports: stopped")


def test_now(db_path, minutes, dry_run):
    now = int(time.time())
    w = {"key": "test", "letter": "TEST", "day": None, "start": now - minutes * 60, "end": now}
    if not dry_run:
        deliver(db_path, w, tag="TEST - ")
        print("Test report e-mailed. Check the inbox (and spam).")
        return
    out = Path(config.REPORTS_DIR) / "batch_test"
    out.mkdir(parents=True, exist_ok=True)
    recipients, low, high = read_settings(db_path)
    result = make_report(db_path, w, out, low, high)
    print(compose(w, result, recipients or ["(none)"], low, high, "TEST - ").as_string()[:1500])
    print(f"\nFiles are in {out}")


def show():
    state = open_state()
    for row in state.execute(
        "SELECT key, sent_ts, attempts, last_error FROM batch_report_log ORDER BY end_ts DESC LIMIT 15"
    ):
        sent = "waiting" if row[1] is None else "skipped" if row[1] == 0 else local_text(row[1])
        print(f"{row[0]:<16} sent: {sent:<20} attempts: {row[2]}  {row[3] or ''}")


def main():
    ap = argparse.ArgumentParser(description="E-mail a report at the end of every batch")
    ap.add_argument("--db", default=str(config.DB_PATH), help="database (default DB_PATH in .env)")
    ap.add_argument("--test-now", action="store_true", help="e-mail a report of the last minutes now")
    ap.add_argument("--minutes", type=int, default=10, help="length of the test report")
    ap.add_argument("--dry-run", action="store_true", help="with --test-now: build files, no e-mail")
    ap.add_argument("--catch-up", action="store_true", help="first start: also send batches of the last 48 h")
    ap.add_argument("--show", action="store_true", help="list the batches already handled")
    args = ap.parse_args()
    if args.show:
        return show()
    if not Path(args.db).exists():
        sys.exit(f"Database not found: {args.db}")
    if args.dry_run and not args.test_now:
        sys.exit("--dry-run only works together with --test-now")
    if args.test_now:
        return test_now(args.db, args.minutes, args.dry_run)
    run(args.db, args.catch_up)


if __name__ == "__main__":
    main()
