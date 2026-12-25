"""Passwords, sessions, sign-in rate limiting and first-run setup. No HTTP here: see gate.py and accounts.py."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable

import anyio
from starlette.concurrency import run_in_threadpool

from ..db import DB

LIFETIME = 30 * 86400.0  # a session ends after this long without use
RENEW_AFTER = 86400.0  # at most one renewal (a database write and a cookie) per day
MIN_PASSWORD = 10
_N, _R, _P = 2**15, 8, 1  # 32 MB and roughly 0.1 s on a PC, 0.4 s on a Raspberry Pi


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    text = unicodedata.normalize("NFC", password).encode("utf-8", "surrogatepass")
    return hashlib.scrypt(text, salt=salt, n=n, r=r, p=p, dklen=32, maxmem=128 * r * (n + p + 2) + 2**20)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = _scrypt(password, salt, _N, _R, _P)
    return "$".join(("scrypt", str(_N), str(_R), str(_P), base64.b64encode(salt).decode(), base64.b64encode(key).decode()))


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != "scrypt":
            return False
        return hmac.compare_digest(_scrypt(password, base64.b64decode(salt), int(n), int(r), int(p)), base64.b64decode(key))
    except ValueError:  # damaged row
        return False


def outdated(stored: str) -> bool:
    return not stored.startswith(f"scrypt${_N}${_R}${_P}$")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (getattr(ip, "ipv4_mapped", None) or ip).is_loopback


def _network(address: str) -> str:
    """One household or server owns a whole IPv6 /64, so that is what gets limited."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return str(ip) if ip.version == 4 else str(ipaddress.ip_network((ip, 64), strict=False))


class Limiter:
    """Slows down password guessing.

    An address waits longer after every failure, up to 15 minutes. Guesses against one username from many addresses
    are held to one per 30 s, never more: a longer wait would let a stranger lock the owner out. Addresses that have
    signed in to that account before, and this machine itself, skip the per-username wait altogether.
    """
    ADDRESS = (5, 900.0)  # free failures, longest wait
    USERNAME = (10, 30.0)
    FORGET = 3600.0
    MAX_ENTRIES = 10_000

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[tuple[str, str], tuple[int, float, float]] = {}  # key -> count, blocked until, last
        self._known: dict[tuple[str, str], None] = {}

    def _keys(self, address: str, username: str) -> list[tuple[tuple[str, str], tuple[int, float]]]:
        net, name = _network(address), username.lower()
        keys = [(("address", net), self.ADDRESS)]
        if name and not is_loopback(address) and (net, name) not in self._known:
            keys.append((("username", name), self.USERNAME))
        return keys

    def attempt(self, address: str, username: str = "") -> float:
        """Seconds to wait, or 0 when the attempt may go ahead. It counts as failed until `success` is called,
        so many parallel guesses cannot slip through before the first one is judged."""
        with self._lock:
            now = self._clock()
            keys = self._keys(address, username)
            wait = max(self._failures.get(k, (0, 0.0, 0.0))[1] - now for k, _ in keys)
            if wait > 0:
                return wait
            for key, (free, longest) in keys:
                count, _, last = self._failures.get(key, (0, 0.0, now))
                count = 1 if now - last > self.FORGET else count + 1
                delay = min(2.0 ** min(count - free, 30), longest) if count > free else 0.0
                self._failures.pop(key, None)  # re-insert, so the dict stays ordered by last failure
                self._failures[key] = (count, now + delay, now)
            while len(self._failures) > self.MAX_ENTRIES:
                self._failures.pop(next(iter(self._failures)))
            return 0.0

    def success(self, address: str, username: str = "") -> None:
        with self._lock:
            net, name = _network(address), username.lower()
            # Only this attempt is taken back: clearing the address would let someone with a viewer account
            # reset the counter between guesses at another account.
            count, _, last = self._failures.get(("address", net), (0, 0.0, 0.0))
            if count > 1:
                self._failures[("address", net)] = (count - 1, 0.0, last)
            else:
                self._failures.pop(("address", net), None)
            if name:
                self._failures.pop(("username", name), None)
                self._known.pop((net, name), None)
                self._known[(net, name)] = None
                while len(self._known) > self.MAX_ENTRIES:
                    self._known.pop(next(iter(self._known)))


@dataclass(frozen=True)
class Session:
    token_hash: str
    user_id: int
    username: str
    role: str
    renewed: bool = False


class Auth:
    def __init__(self, db: DB) -> None:
        self.db = db
        self.limiter = Limiter()
        self._hashing = anyio.CapacityLimiter(2)  # scrypt needs 32 MB per run; a burst must not exhaust a small device
        self._decoy = hash_password(secrets.token_hex())
        # Letters and digits that are hard to confuse, because this gets typed on a phone.
        self.setup_token = "-".join("".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(4))
                                    for _ in range(4)) if self.setup_needed() else ""

    # --- accounts -------------------------------------------------------------
    def setup_needed(self) -> bool:
        return self.db.one("SELECT 1 FROM users LIMIT 1") is None

    def setup_token_matches(self, given: str) -> bool:
        given = re.sub(r"[\s-]", "", given).lower()
        return bool(self.setup_token) and hmac.compare_digest(given.encode(), self.setup_token.replace("-", "").encode())

    async def hash(self, password: str) -> str:
        return await anyio.to_thread.run_sync(hash_password, password, limiter=self._hashing)

    def create_first_admin(self, username: str, pwhash: str) -> int | None:
        """None when somebody else finished setup first."""
        with self.db.lock:
            if not self.setup_needed():
                return None
            user_id = self.add_user(username, pwhash, "admin")
            self.setup_token = ""
            return user_id

    def add_user(self, username: str, pwhash: str, role: str) -> int:
        return self.db.execute("INSERT INTO users(username,pwhash,role,created) VALUES(?,?,?,?)",
                               (username, pwhash, role, time.time()))

    async def verify(self, username: str, password: str) -> dict[str, Any] | None:
        """The user row when the password is right. An unknown user costs the same time as a wrong password."""
        row = await run_in_threadpool(self.db.one, "SELECT * FROM users WHERE username=?", (username,))
        stored = row["pwhash"] if row else self._decoy
        if not await anyio.to_thread.run_sync(check_password, password, stored, limiter=self._hashing) or not row:
            return None
        if outdated(stored):
            row["pwhash"] = await self.hash(password)
            await run_in_threadpool(self.db.execute, "UPDATE users SET pwhash=? WHERE id=? AND pwhash=?",
                                    (row["pwhash"], row["id"], stored))
        return row

    def set_password(self, user_id: int, pwhash: str, spare: str = "") -> None:
        """Also ends the user's sessions, except the one whose token hash is `spare`."""
        with self.db.lock:
            self.db.execute("UPDATE users SET pwhash=? WHERE id=?", (pwhash, user_id))
            self.db.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (user_id, spare))

    # The last admin is protected inside the statement itself, so two requests at once cannot remove both admins.
    _NOT_LAST = "(role<>'admin' OR (SELECT count(*) FROM users WHERE role='admin')>1)"

    def set_role(self, user_id: int, role: str) -> bool:
        return self.db.execute(f"UPDATE users SET role=? WHERE id=? AND (?='admin' OR {self._NOT_LAST})",
                               (role, user_id, role)) > 0

    def delete_user(self, user_id: int) -> bool:
        return self.db.execute(f"DELETE FROM users WHERE id=? AND {self._NOT_LAST}", (user_id,)) > 0  # sessions cascade

    # --- sessions -------------------------------------------------------------
    def open_session(self, user: dict[str, Any], agent: str) -> str | None:
        """A new session token, or None if the user was deleted or got a new password while signing in."""
        token, now = secrets.token_urlsafe(32), time.time()
        with self.db.lock:
            if not self.db.one("SELECT 1 FROM users WHERE id=? AND pwhash=?", (user["id"], user["pwhash"])):
                return None
            self.db.execute("DELETE FROM sessions WHERE expires<?", (now,))
            self.db.execute("INSERT INTO sessions VALUES(?,?,?,?,?)",
                            (_digest(token), user["id"], now, now + LIFETIME, agent[:200]))
        return token

    def session(self, token: str | None) -> Session | None:
        if not token:
            return None
        digest, now = _digest(token), time.time()
        row = self.db.one("SELECT u.id, u.username, u.role, s.expires FROM sessions s JOIN users u ON u.id=s.user_id "
                          "WHERE s.token_hash=? AND s.expires>?", (digest, now))
        if not row:
            return None
        renew = row["expires"] < now + LIFETIME - RENEW_AFTER
        if renew:
            self.db.execute("UPDATE sessions SET expires=? WHERE token_hash=?", (now + LIFETIME, digest))
        return Session(digest, row["id"], row["username"], row["role"], renew)

    def alive(self, session: Session) -> bool:
        """For open WebSockets. Does not renew: only an HTTP response can move the cookie's own expiry."""
        return self.db.one("SELECT 1 FROM sessions WHERE token_hash=? AND expires>?",
                           (session.token_hash, time.time())) is not None

    def close_session(self, session: Session) -> None:
        self.db.execute("DELETE FROM sessions WHERE token_hash=?", (session.token_hash,))
