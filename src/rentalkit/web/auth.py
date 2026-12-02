"""Single-user password login for the web interface."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets as pysecrets
import time

from ..errors import RentalkitError
from ..secrets import SecretStore

WEB_PASSWORD = "web.password_hash"
WEB_SESSION_SECRET = "web.session_secret"
MIN_PASSWORD_LENGTH = 10
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, salt_text, digest_text = stored.split("$")
        if scheme != "scrypt":
            return False
        salt, expected = base64.b64decode(salt_text), base64.b64decode(digest_text)
    except ValueError:
        return False
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(digest, expected)


def set_password(secrets: SecretStore, password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise RentalkitError(f"the web password needs at least {MIN_PASSWORD_LENGTH} characters")
    secrets.set(WEB_PASSWORD, hash_password(password))


def session_secret(secrets: SecretStore) -> str:
    value = secrets.get(WEB_SESSION_SECRET)
    if not value:
        value = pysecrets.token_urlsafe(48)
        secrets.set(WEB_SESSION_SECRET, value)
    return value


class LoginThrottle:
    """Lock a client out for a while after repeated wrong passwords."""

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}

    def blocked(self, client: str) -> bool:
        cutoff = time.monotonic() - LOCKOUT_SECONDS
        recent = [t for t in self._failures.get(client, []) if t > cutoff]
        self._failures[client] = recent
        return len(recent) >= MAX_FAILURES

    def failed(self, client: str) -> None:
        self._failures.setdefault(client, []).append(time.monotonic())

    def succeeded(self, client: str) -> None:
        self._failures.pop(client, None)
