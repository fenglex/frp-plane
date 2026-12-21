"""Passwords, pull tokens and browser sessions.

- User passwords: scrypt (stdlib, no native dependency).
- Client pull tokens: 32 random bytes; only sha256 is stored (they are high-entropy,
  so a plain hash is sufficient and keeps verification cheap).
- Browser sessions: server-side rows in SQLite; the cookie holds an opaque random
  token whose sha256 is the primary key. CSRF token is per-session.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import threading
import time
from datetime import timedelta
from functools import lru_cache

from sqlalchemy import select

from .models import Session as DbSession
from .models import User, utcnow

COOKIE_NAME = "frpc_session"
# scrypt N=2^16, r=8, p=1: 64 MiB per hash, well above OWASP's N=2^15 minimum; only paid at login
# and password change. maxmem must be raised because OpenSSL's default cap is 32 MiB.
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**16, 8, 1
_SCRYPT_MAXMEM = 256 * 1024 * 1024
log = logging.getLogger("frp_plane.auth")


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=_SCRYPT_MAXMEM)


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    return "scrypt$%d$%d$%d$%s$%s" % (
        _SCRYPT_N,
        _SCRYPT_R,
        _SCRYPT_P,
        salt.hex(),
        base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        n, r, p = int(n), int(r), int(p)
        if not (1024 <= n <= 2**20 and 1 <= r <= 32 and 1 <= p <= 8):  # refuse absurd parameters from a tampered row
            return False
        dk = _scrypt(password, bytes.fromhex(salt_hex), n, r, p)
        return hmac.compare_digest(base64.b64encode(dk).decode(), hash_b64)
    except (ValueError, TypeError):
        return False


@lru_cache(maxsize=1)
def dummy_hash() -> str:
    """A valid hash of an unused password. Verify against it when the username does not exist so a
    login attempt costs the same scrypt time either way (no account enumeration by latency)."""
    return hash_password("dummy-password-for-timing")


def password_needs_rehash(stored: str) -> bool:
    """True when the stored hash uses weaker parameters than the current ones."""
    try:
        algo, n, r, p, _salt, _hash = stored.split("$")
    except ValueError:
        return True
    return (algo, int(n), int(r), int(p)) != ("scrypt", _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)


# ---------------------------------------------------------------- tokens
def new_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def gen_password(length: int = 20) -> str:
    alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(length))


# ---------------------------------------------------------------- sessions
def create_session(db, user_id: int, ip: str, ua: str, idle_minutes: int) -> tuple[str, str]:
    token = new_token(32)
    csrf = new_token(24)
    now = utcnow()
    row = DbSession(
        id=hash_token(token),
        user_id=user_id,
        csrf=csrf,
        created_at=now,
        last_active=now,
        expires_at=now + timedelta(minutes=idle_minutes),
        ip=ip[:64],
        ua=ua[:256],
    )
    db.add(row)
    db.flush()
    return token, csrf


def get_session(db, token: str | None, idle_minutes: int):
    """Return (session_row, user_row) if valid, else (None, None). Sliding expiry."""
    if not token:
        return None, None
    row = db.get(DbSession, hash_token(token))
    if row is None:
        return None, None
    now = utcnow()
    if row.expires_at < now:
        db.delete(row)
        db.flush()
        return None, None
    if (now - row.last_active).total_seconds() > 60:
        row.last_active = now
        row.expires_at = now + timedelta(minutes=idle_minutes)
        db.flush()
    user = db.get(User, row.user_id)
    if user is None or user.disabled:
        db.delete(row)
        db.flush()
        return None, None
    return row, user


def destroy_session(db, token: str | None) -> None:
    if not token:
        return
    row = db.get(DbSession, hash_token(token))
    if row is not None:
        db.delete(row)
        db.flush()


def purge_expired_sessions(db) -> int:
    now = utcnow()
    stale = db.scalars(select(DbSession).where(DbSession.expires_at < now)).all()
    for s in stale:
        db.delete(s)
    if stale:
        db.flush()
    return len(stale)


# ---------------------------------------------------------------- login throttle
class LoginThrottle:
    """Brute-force protection that never locks the account (there is one admin; locking it
    would let anyone keep the operator out with five requests per interval).

    - Per source IP: after `max_failures` failures within `window` seconds, requests from that
      IP are refused for `window` seconds (`retry_after` > 0). Other IPs are unaffected.
    - Global: every failure adds a short delay (0.5 s doubling, capped at 5 s) to every login
      attempt, which slows distributed guessing; cleared by a successful login.
    - Bounded memory: expired entries are pruned on every call and the IP table is capped.
    """

    MAX_IPS = 10_000
    MAX_DELAY = 5.0

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}
        self._blocked: dict[str, float] = {}
        self._global: list[float] = []
        self._lock = threading.Lock()

    @staticmethod
    def _recent(times: list[float], now: float, window: float) -> list[float]:
        return [t for t in times if now - t < window]

    def _prune(self, now: float, window: float) -> None:
        self._fails = {k: v for k, v in self._fails.items() if v}
        self._blocked = {k: until for k, until in self._blocked.items() if until > now}
        self._global = self._recent(self._global, now, window)
        if len(self._fails) >= self.MAX_IPS:  # evict before the caller inserts the new entry
            oldest = sorted(self._fails, key=lambda k: self._fails[k][0] if self._fails[k] else 0)
            for k in oldest[: len(self._fails) - self.MAX_IPS + 1]:
                self._fails.pop(k, None)
                self._blocked.pop(k, None)

    def retry_after(self, ip: str) -> float:
        """Seconds this IP must wait before trying again (0 = go ahead)."""
        with self._lock:
            return max(0.0, self._blocked.get(ip, 0.0) - time.time())

    def delay(self) -> float:
        """Penalty sleep for the next attempt, from the global failure history."""
        with self._lock:
            n = len(self._recent(self._global, time.time(), 600))
            return min(0.5 * (2 ** (n - 1)), self.MAX_DELAY) if n else 0.0

    def record_failure(self, ip: str, max_failures: int, window: int) -> bool:
        """Returns True when this failure puts the IP on the refuse list."""
        with self._lock:
            now = time.time()
            self._prune(now, window)
            recent = self._recent(self._fails.get(ip, []), now, window) + [now]
            self._fails[ip] = recent
            self._global.append(now)
            if len(recent) >= max_failures:
                self._blocked[ip] = now + window
                self._fails[ip] = []
                return True
            return False

    def reset(self) -> None:
        with self._lock:
            self._global.clear()


def audit(event: str, **fields) -> None:
    """Security-relevant events go to the journal (WARNING level so they survive default filters)."""
    log.warning("%s %s", event, " ".join(f"{k}={v!r}" for k, v in fields.items()))
