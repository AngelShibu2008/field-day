"""Accounts and session tokens (AUTH_MODE=token).

Passwords: scrypt (n=2¹⁴, r=8, p=1, 16-byte salt), compared in constant time.
Tokens: base64url(JSON {sub, ver, exp}) + "." + base64url(HMAC-SHA256(secret, payload)). `ver` is the
user's token_version, so "sign out everywhere" invalidates all tokens at once. The secret is
SECRET_KEY, or a generated development key in backend/.session_key (git-ignored).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from functools import lru_cache

from ..config import BACKEND_DIR, get_settings

DEV_SECRET_FILE = BACKEND_DIR / ".session_key"


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 401):
        super().__init__(message)
        self.status_code = status_code


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, n, r, p, salt, digest = stored.split("$")
    test = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    return hmac.compare_digest(test, base64.b64decode(digest))


@lru_cache
def _secret() -> bytes:
    key = get_settings().secret_key.strip()
    if key:
        return key.encode()
    if DEV_SECRET_FILE.exists():
        return DEV_SECRET_FILE.read_text().strip().encode()
    key = secrets.token_urlsafe(48)
    DEV_SECRET_FILE.write_text(key)
    os.chmod(DEV_SECRET_FILE, 0o600)
    return key.encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def issue_token(user_id: int, token_version: int) -> str:
    exp = int(time.time()) + get_settings().session_ttl_hours * 3600
    payload = _b64(json.dumps({"sub": user_id, "ver": token_version, "exp": exp}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{sig}"


def read_token(token: str) -> dict:
    try:
        payload, sig = token.split(".")
    except ValueError:
        raise AuthError("Malformed token") from None
    expected = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        raise AuthError("Invalid token")
    data = json.loads(_unb64(payload))
    if data.get("exp", 0) < time.time():
        raise AuthError("Session expired; sign in again")
    return data


# Simple per-identifier attempt limiter (process-local): 5 failures per 5 minutes.
_attempts: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()


def check_attempts(key: str) -> None:
    now = time.time()
    with _lock:
        q = _attempts[key]
        while q and q[0] < now - 300:
            q.popleft()
        if len(q) >= 5:
            raise AuthError("Too many attempts; try again in a few minutes.", 429)


def record_failure(key: str) -> None:
    with _lock:
        _attempts[key].append(time.time())
