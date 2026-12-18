"""Central settings for every module. Values come from the environment or a .env file."""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _text(name, default=""):
    return os.getenv(name, default).strip()


def _float(name):
    value = _text(name)
    return float(value) if value else None


DATA_DIR = Path(_text("DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = Path(_text("DB_PATH", str(DATA_DIR / "logger.db")))
REPORTS_DIR = Path(_text("REPORTS_DIR", str(BASE_DIR / "reports")))
TIMEZONE = _text("TIMEZONE", "Asia/Kolkata")

SITE_NAME = _text("SITE_NAME", "Data Logger")
OUTBOX_DIR = Path(_text("OUTBOX_DIR", str(REPORTS_DIR / "outbox")))

ALARM_LOW_C = _float("ALARM_LOW_C")
ALARM_HIGH_C = _float("ALARM_HIGH_C")
ALARM_DELAY_S = int(_text("ALARM_DELAY_S", "10"))  # must last this long to count
ALARM_CLEAR_DELAY_S = int(
    _text("ALARM_CLEAR_DELAY_S", "10")
)  # back to normal this long to clear
ALARM_HYSTERESIS_C = float(_text("ALARM_HYSTERESIS_C", "1.0"))  # extra margin to clear
ALARM_REPEAT_MIN = int(_text("ALARM_REPEAT_MIN", "30"))  # reminder interval (0 = never)
ALARM_SEND_CLEAR = _text("ALARM_SEND_CLEAR", "1").lower() not in (
    "0",
    "false",
    "no",
    "off",
)  # email when an alarm clears
FAULT_DELAY_S = int(_text("FAULT_DELAY_S", "10"))  # no valid reading for this long
NO_DATA_S = int(_text("NO_DATA_S", "30"))  # no new rows for this long

AUTH_SECRET = _text("AUTH_SECRET")
ENGINEER_HASH = _text("ENGINEER_HASH")
SUPERVISOR_HASH = _text("SUPERVISOR_HASH")
TOKEN_HOURS = float(_text("TOKEN_HOURS", "12"))
SMTP_HOST = _text("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(_text("SMTP_PORT", "587"))
SMTP_USER = _text("SMTP_USER")
SMTP_PASSWORD = _text("SMTP_PASSWORD")
ALERT_RECIPIENTS = [
    a.strip() for a in _text("ALERT_RECIPIENTS").split(",") if a.strip()
]

for folder in (DATA_DIR, REPORTS_DIR):
    folder.mkdir(parents=True, exist_ok=True)
