"""Sign in with Google (OpenID Connect authorization-code flow with PKCE).

Separate from Google Calendar authorization: its own callback URL, its own state table, and only
the `openid email profile` scopes. Google's access token is discarded; nothing from Google is kept
except the account's stable `sub`, and (for new accounts) its verified email and name.

Endpoints and issuer verified against https://accounts.google.com/.well-known/openid-configuration
(2026-11-29): RS256 ID tokens, keys at https://www.googleapis.com/oauth2/v3/certs, S256 PKCE.

Defences, in order:
* `state`: random, stored only as a SHA-256 hash, single use, 10 minutes.
* Browser binding: an HttpOnly, SameSite=Lax cookie set when the flow starts must come back with
  the callback (stops a stolen callback URL being replayed in another browser: login CSRF).
* PKCE S256: the code is useless without the verifier, which never leaves the server.
* `nonce`: must appear in the ID token (stops token replay/injection).
* ID token: signature (Google's published keys), `iss`, `aud`, `azp`, `exp`/`iat`, `sub`.
* Hand-off: the browser receives a one-time code in the URL *fragment* (never sent to servers or
  in Referer headers), valid for 2 minutes and only together with the random key the starting tab
  kept in sessionStorage. The session token itself never appears in a URL.
* Existing email/password accounts are linked only after the user enters that account's password
  and confirms; Google's email must be verified.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import GoogleSignInFlow, User
from .crypto import decrypt, encrypt

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")  # Google documents both forms
SCOPES = "openid email profile"
COOKIE = "sunpocket_google_signin"
COOKIE_PATH = "/auth/google/login"
FLOW_TTL = 600
RESULT_TTL = 120
CLOCK_SKEW = 60
CLIENT_KEY = re.compile(r"^[A-Za-z0-9_-]{32,128}$")

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Test seam (httpx.MockTransport). Also clears the cached signing keys."""
    global _transport
    _transport = transport
    _jwks.clear()


def _http() -> httpx.Client:
    return httpx.Client(timeout=15.0, transport=_transport)


class SignInError(Exception):
    """`code` goes to the browser (no secrets); the message is for logs/tests."""

    def __init__(self, code: str, message: str = "", status_code: int = 400):
        super().__init__(message or code)
        self.code = code
        self.status_code = status_code


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def valid_client_key(key: str | None) -> bool:
    return bool(key and CLIENT_KEY.fullmatch(key))


# ── Start ──────────────────────────────────────────────────────────────────


def start(db: Session, client_key: str, timezone: str | None) -> tuple[str, str]:
    """Returns (Google authorization URL, browser-binding cookie value)."""
    s = get_settings()
    if not s.google_signin_configured:
        raise SignInError("not_configured", "Google sign-in isn't configured", 503)
    if not valid_client_key(client_key):
        raise SignInError("invalid_request", "client key missing or malformed")
    now = int(time.time())
    db.execute(delete(GoogleSignInFlow).where(GoogleSignInFlow.expires_at < now - 3600))
    state, nonce, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    db.add(GoogleSignInFlow(
        state_hash=_sha(state), browser_hash=_sha(browser), client_hash=_sha(client_key), nonce=nonce,
        code_verifier_enc=encrypt(verifier), timezone=(timezone or "")[:64] or None, expires_at=now + FLOW_TTL,
    ))
    db.commit()
    params = {
        "client_id": s.google_client_id,
        "redirect_uri": s.google_login_callback,
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{AUTH_URL}?{urlencode(params)}", browser


# ── ID token verification ─────────────────────────────────────────────────

_jwks: dict[str, Any] = {}
_jwks_lock = threading.Lock()
JWKS_TTL = 3600
JWKS_MIN_REFETCH = 60


def _signing_key(kid: str):
    with _jwks_lock:
        now = time.time()
        keys = _jwks.get("keys") or {}
        stale = now - _jwks.get("fetched", 0) > JWKS_TTL
        # Unknown kid → Google may have rotated keys; refetch, but not more than once a minute.
        if stale or (kid not in keys and now - _jwks.get("fetched", 0) > JWKS_MIN_REFETCH):
            with _http() as http:
                resp = http.get(JWKS_URL)
            if resp.status_code != 200:
                raise SignInError("google_unavailable", f"JWKS fetch failed: {resp.status_code}", 502)
            keys = {k["kid"]: k for k in resp.json().get("keys", []) if k.get("kid")}
            _jwks.update(keys=keys, fetched=now)
        jwk = keys.get(kid)
    if jwk is None:
        raise SignInError("invalid_token", "ID token signed with an unknown key")
    return jwt.PyJWK(jwk, algorithm="RS256").key


def verify_id_token(token: str, nonce: str) -> dict[str, Any]:
    s = get_settings()
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise SignInError("invalid_token", f"unreadable ID token: {type(exc).__name__}") from None
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise SignInError("invalid_token", f"unexpected ID token algorithm {header.get('alg')!r}")
    key = _signing_key(header["kid"])
    try:
        claims = jwt.decode(
            token, key, algorithms=["RS256"], audience=s.google_client_id, issuer=list(ISSUERS),
            leeway=CLOCK_SKEW, options={"require": ["iss", "aud", "exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise SignInError("invalid_token", f"ID token rejected: {type(exc).__name__}") from None
    if claims.get("azp") and claims["azp"] != s.google_client_id:
        raise SignInError("invalid_token", "ID token was issued to another client")
    if not isinstance(claims.get("nonce"), str) or not _same(claims["nonce"], nonce):
        raise SignInError("invalid_token", "nonce mismatch")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise SignInError("invalid_token", "missing sub")
    return claims


# ── Callback ───────────────────────────────────────────────────────────────


def _exchange(code: str, verifier: str) -> str:
    s = get_settings()
    with _http() as http:
        resp = http.post(TOKEN_URL, data={
            "code": code, "client_id": s.google_client_id, "client_secret": s.google_client_secret,
            "redirect_uri": s.google_login_callback, "grant_type": "authorization_code", "code_verifier": verifier,
        })
    if resp.status_code != 200:
        try:
            reason = str(resp.json().get("error") or resp.status_code)  # never echo token material
        except ValueError:
            reason = str(resp.status_code)
        raise SignInError("token_exchange", f"Google rejected the code ({reason})")
    id_token = resp.json().get("id_token")
    if not id_token:
        raise SignInError("invalid_token", "no ID token in the response")
    return id_token  # the access token is deliberately dropped


def _verified_email(claims: dict[str, Any]) -> str | None:
    email = claims.get("email")
    verified = claims.get("email_verified") in (True, "true")
    return email.strip().lower() if verified and isinstance(email, str) and "@" in email else None


def _new_user(db: Session, claims: dict[str, Any], email: str | None, tz: str | None) -> User:
    from ..deps import valid_timezone

    taken = email is not None and db.scalar(select(User.id).where(User.auth_subject == email)) is not None
    user = User(
        auth_subject=email if email and not taken else f"google:{claims['sub']}",
        email=email, google_sub=claims["sub"],
        display_name=(claims.get("name") or "").strip()[:120] or None,
        timezone=tz if tz and valid_timezone(tz) else "UTC",
    )
    db.add(user)
    return user


def complete_callback(db: Session, state: str, code: str, browser: str | None) -> str:
    """Validates the callback and returns the one-time result code for the browser."""
    if not get_settings().google_signin_configured:
        raise SignInError("not_configured", "Google sign-in isn't configured", 503)
    flow = db.scalar(select(GoogleSignInFlow).where(GoogleSignInFlow.state_hash == _sha(state))) if state else None
    if flow is None or flow.callback_used or flow.expires_at < time.time():
        raise SignInError("expired", "unknown, used or expired state")
    flow.callback_used = True  # single use, whatever happens next
    db.commit()
    if not browser or not _same(_sha(browser), flow.browser_hash):
        raise SignInError("browser_mismatch", "the sign-in was started in a different browser")
    claims = verify_id_token(_exchange(code, decrypt(flow.code_verifier_enc)), flow.nonce)
    sub, email = claims["sub"], _verified_email(claims)

    user = db.scalar(select(User).where(User.google_sub == sub))
    result = "login"
    if user is None and email:
        existing = db.scalar(select(User).where(or_(User.auth_subject == email, User.email == email))
                             .order_by(User.password_hash.is_(None), User.id))
        if existing is not None:
            if existing.google_sub:
                raise SignInError("linked_elsewhere", "this email's account is linked to another Google account", 409)
            if not existing.password_hash:
                raise SignInError("link_unavailable", "existing account has no password to verify ownership", 409)
            user, result = existing, "link"
    if user is None:
        user = _new_user(db, claims, email, flow.timezone)
        try:
            db.flush()
        except IntegrityError:  # the same Google account finished a parallel sign-in first
            db.rollback()
            flow = db.merge(flow)
            user = db.scalar(select(User).where(User.google_sub == sub))
            if user is None:
                raise SignInError("server", "could not create the account", 500) from None

    handoff = secrets.token_urlsafe(32)
    flow.result, flow.user_id = result, user.id
    flow.result_code_hash, flow.result_expires_at = _sha(handoff), int(time.time()) + RESULT_TTL
    flow.google_sub, flow.google_email = sub, email
    flow.google_name = (claims.get("name") or "").strip()[:120] or None
    db.commit()
    return handoff


# ── Hand-off to the app ────────────────────────────────────────────────────


@dataclass
class Outcome:
    status: str  # "signed_in" | "link_required"
    user: User
    flow: GoogleSignInFlow


def _pending(db: Session, code: str, client_key: str) -> GoogleSignInFlow:
    flow = db.scalar(select(GoogleSignInFlow).where(GoogleSignInFlow.result_code_hash == _sha(code))) if code else None
    if (flow is None or flow.result_used or (flow.result_expires_at or 0) < time.time()
            or not valid_client_key(client_key) or not _same(_sha(client_key), flow.client_hash)):
        raise SignInError("expired", "This Google sign-in has expired. Please try again.")
    return flow


def redeem(db: Session, code: str, client_key: str) -> Outcome:
    flow = _pending(db, code, client_key)
    user = db.get(User, flow.user_id)
    if user is None:
        raise SignInError("expired", "This Google sign-in has expired. Please try again.")
    if flow.result == "login":
        flow.result_used = True
        db.commit()
        return Outcome("signed_in", user, flow)
    return Outcome("link_required", user, flow)  # not consumed: the link step still needs it


def link(db: Session, code: str, client_key: str, password: str) -> User:
    """Link Google to an existing email/password account after the user proves ownership."""
    from . import auth

    flow = _pending(db, code, client_key)
    if flow.result != "link":
        raise SignInError("expired", "Nothing to link. Please try again.")
    user = db.get(User, flow.user_id)
    key = f"google-link:{user.id if user else 0}"
    try:
        auth.check_attempts(key)
    except auth.AuthError as exc:
        raise SignInError("too_many_attempts", str(exc), exc.status_code) from None
    if user is None or not auth.verify_password(password, user.password_hash):
        auth.record_failure(key)
        raise SignInError("wrong_password", "Password is incorrect.", 401)
    if user.google_sub and user.google_sub != flow.google_sub:
        raise SignInError("linked_elsewhere", "This account is already linked to another Google account.", 409)
    other = db.scalar(select(User).where(User.google_sub == flow.google_sub, User.id != user.id))
    if other is not None:
        raise SignInError("linked_elsewhere", "This Google account is already used by another Sunpocket account.", 409)
    user.google_sub = flow.google_sub
    if not user.display_name and flow.google_name:
        user.display_name = flow.google_name
    flow.result_used = True
    db.commit()
    return user


def separate_account(db: Session, code: str, client_key: str) -> User:
    """Instead of linking, start a new Sunpocket account for this Google account (the existing
    email/password account is left untouched). For people who can't or don't want to link."""
    flow = _pending(db, code, client_key)
    if flow.result != "link":
        raise SignInError("expired", "Nothing to set up. Please try again.")
    user = db.scalar(select(User).where(User.google_sub == flow.google_sub))
    if user is None:
        user = _new_user(db, {"sub": flow.google_sub, "name": flow.google_name}, None, flow.timezone)
        user.email = flow.google_email  # shown in the app; sign-in stays keyed on Google's sub
    flow.result_used = True
    db.commit()
    return user
