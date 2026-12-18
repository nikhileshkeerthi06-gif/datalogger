"""Passwords and login tokens. Standard library only, nothing to install."""

import base64
import hashlib
import hmac
import json
import math
import os
import time

ITERATIONS = 200_000
ROLES = ("engineer", "supervisor")


def hash_password(password: str, iterations: int = ITERATIONS) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256:{iterations}:{salt.hex()}:{digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_hex, digest_hex = stored.split(":")
        if scheme != "pbkdf2_sha256":
            return False
        expected = bytes.fromhex(digest_hex)
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(digest, expected)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(body: str, secret: str) -> str:
    return _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())


def make_token(role: str, secret: str, ttl_s: float, now: float | None = None) -> str:
    now = time.time() if now is None else now
    body = _b64(json.dumps({"role": role, "exp": int(now + ttl_s)}).encode())
    return f"{body}.{_sign(body, secret)}"


def read_token(token: str, secret: str, now: float | None = None) -> dict | None:
    """The token's data, or None if it is missing, forged, expired or has an unknown role."""
    if not secret or not token or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    if not hmac.compare_digest(sig.encode(), _sign(body, secret).encode()):
        return None
    try:
        data = json.loads(_unb64(body))
    except ValueError:
        return None
    now = time.time() if now is None else now
    if not isinstance(data, dict) or data.get("role") not in ROLES:
        return None
    if data.get("exp", 0) < now:
        return None
    return data


class LoginLimiter:
    """After max_fails wrong passwords, that user and address are locked for lock_s seconds."""

    def __init__(self, max_fails: int = 5, lock_s: int = 300) -> None:
        self.max_fails = max_fails
        self.lock_s = lock_s
        self._fails: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._fails.get(key, []) if now - t < self.lock_s]
        if recent:
            self._fails[key] = recent
        else:
            self._fails.pop(key, None)
        return recent

    def blocked_for(self, key: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        recent = self._recent(key, now)
        if len(recent) >= self.max_fails:
            return math.ceil(self.lock_s - (now - recent[-1]))
        return 0

    def fail(self, key: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._recent(key, now)
        self._fails.setdefault(key, []).append(now)

    def ok(self, key: str) -> None:
        self._fails.pop(key, None)

    def reset(self) -> None:
        self._fails.clear()


limiter = LoginLimiter()
