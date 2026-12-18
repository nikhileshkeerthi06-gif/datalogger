# ruff: noqa
"""Alarm settings the supervisor can change from the website.

Stored as one row per setting in the table `settings` of the logger database.
alarms.py re-reads them every few seconds. api.py reads them for the dashboard and
writes them when a supervisor saves. Anything not stored here still comes from .env.
"""

import json
import math
import re
import sqlite3

import config

EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
ALIASES = {"email_on": "emailOn"}
SPEC = {
    "low": ("float", -50.0, 200.0),
    "high": ("float", -50.0, 200.0),
    "hysteresis": ("float", 0.0, 20.0),
    "alarmDelaySec": ("int", 0, 3600),
    "clearDelaySec": ("int", 0, 3600),
    "repeatMin": ("int", 0, 1440),
    "emailOn": ("bool", None, None),
    "recipients": ("list", None, None),
}
TABLE = """
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,          -- JSON
    updated_ts INTEGER,
    updated_by TEXT
)
"""


def _number(name, value, kind, lo, hi):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError(f"{name} must be a number.")
    if kind == "int":
        if value != int(value):
            raise ValueError(f"{name} must be a whole number.")
        value = int(value)
    else:
        value = round(float(value), 2)
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}.")
    return value


def _recipients(value):
    if isinstance(value, str):
        value = re.split(r"[,;\s]+", value)
    if not isinstance(value, list):
        raise ValueError("recipients must be a list of email addresses.")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("recipients must be email addresses.")
        item = item.strip()
        if not item:
            continue
        if not EMAIL.match(item):
            raise ValueError(f"'{item}' is not a valid email address.")
        if item.lower() not in [o.lower() for o in out]:
            out.append(item)
    if not out:
        raise ValueError("Give at least one recipient, or switch email off.")
    if len(out) > 10:
        raise ValueError("At most 10 recipients.")
    return out


def clean(payload):
    """Check the settings in `payload`. Unknown keys are ignored. Raises ValueError."""
    out = {}
    for raw, value in payload.items():
        name = ALIASES.get(raw, raw)
        if name not in SPEC:
            continue
        kind, lo, hi = SPEC[name]
        if kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be true or false.")
            out[name] = value
        elif kind == "list":
            out[name] = _recipients(value)
        else:
            out[name] = _number(name, value, kind, lo, hi)
    return out


def check_combo(values):
    """Checks that need several settings together (pass the merged settings)."""
    low, high, hyst = values.get("low"), values.get("high"), values.get("hysteresis")
    if low is not None and high is not None:
        if low >= high:
            raise ValueError("Low limit must be below the high limit.")
        if hyst is not None and hyst >= high - low:
            raise ValueError(
                "Hysteresis must be smaller than the gap between the limits."
            )


def ensure_table(con):
    con.execute(TABLE)
    con.commit()


def read_overrides(con):
    """Saved settings as a dict. Missing table or damaged rows are skipped."""
    try:
        rows = con.execute("SELECT key, value FROM settings").fetchall()
    except sqlite3.Error:
        return {}
    out = {}
    for key, text in rows:
        try:
            out.update(clean({key: json.loads(text)}))
        except ValueError:  # includes bad JSON
            continue
    return out


def write(con, values, user, now):
    """Save settings. The caller has already made sure the table exists."""
    for key, value in values.items():
        con.execute(
            "INSERT INTO settings (key, value, updated_ts, updated_by) VALUES (?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_ts=excluded.updated_ts, updated_by=excluded.updated_by",
            (key, json.dumps(value), now, user),
        )
    con.commit()


def base_from_config():
    return {
        "low": config.ALARM_LOW_C,
        "high": config.ALARM_HIGH_C,
        "hysteresis": config.ALARM_HYSTERESIS_C,
        "alarmDelaySec": config.ALARM_DELAY_S,
        "clearDelaySec": config.ALARM_CLEAR_DELAY_S,
        "repeatMin": config.ALARM_REPEAT_MIN,
        "emailOn": True,
        "recipients": list(config.ALERT_RECIPIENTS),
    }


def effective(con):
    """The settings in force: .env values, overridden by what the supervisor saved."""
    values = base_from_config()
    values.update(read_overrides(con))
    return values
