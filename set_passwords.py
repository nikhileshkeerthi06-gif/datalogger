"""Sets the engineer and supervisor passwords. Writes only hashes to .env.

Run:  python set_passwords.py
Press Enter on a prompt to keep that user's current password.
"""

import getpass
import os
import secrets
from pathlib import Path

import auth

ENV = Path(__file__).resolve().parent / ".env"


def read_lines() -> list[str]:
    return ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []


def get_value(lines: list[str], key: str) -> str:
    for line in lines:
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip()
    return ""


def set_value(lines: list[str], key: str, value: str) -> None:
    for i, line in enumerate(lines):
        if line.startswith(key + "="):
            lines[i] = f"{key}={value}"
            return
    lines.append(f"{key}={value}")


def ask(role: str) -> str | None:
    while True:
        first = getpass.getpass(f"New {role} password (Enter = keep current): ")
        if not first:
            return None
        if len(first) < 8:
            print("  Use at least 8 characters.")
            continue
        if getpass.getpass(f"Repeat {role} password: ") != first:
            print("  The two entries differ. Try again.")
            continue
        return first


def main() -> None:
    lines = read_lines()
    if not get_value(lines, "AUTH_SECRET"):
        set_value(lines, "AUTH_SECRET", secrets.token_hex(32))
        print("Created a new signing key (AUTH_SECRET).")
    for role in auth.ROLES:
        password = ask(role)
        if password:
            set_value(lines, f"{role.upper()}_HASH", auth.hash_password(password))
            print(f"  {role}: password saved (hash only).")
        elif not get_value(lines, f"{role.upper()}_HASH"):
            print(
                f"  WARNING: {role} has no password yet, so that login will not work."
            )
    tmp = ENV.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, ENV)
    print("Done. .env updated. Restart uvicorn if it is running without --reload.")


if __name__ == "__main__":
    main()
