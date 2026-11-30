"""Accounts: register, log in, sign out everywhere, auth mode."""

from typing import Annotated

import logging
from urllib.parse import urlencode, urlsplit

import httpx

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from ..config import get_settings
from ..deps import DB, CurrentUser, valid_timezone
from ..models import User
from ..services import auth
from ..services import google_signin as gs

router = APIRouter(prefix="/api/auth")
log = logging.getLogger(__name__)
login_router = APIRouter()  # /auth/google/login/* must live on the host of the login callback URL


class Login(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=200)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("Enter a valid email address")
        return v


class Credentials(Login):
    """Sign-up: same rules the sign-up form shows (8+ characters, at least one number)."""

    password: str = Field(min_length=8, max_length=200)
    name: str | None = Field(default=None, max_length=120)
    timezone: str | None = None

    @field_validator("password")
    @classmethod
    def _password(cls, v: str) -> str:
        if not any(ch.isdigit() for ch in v):
            raise ValueError("Use at least 8 characters, including a number")
        return v


def _out(user: User) -> dict:
    return {"token": auth.issue_token(user.id, user.token_version or 0), "token_type": "bearer",
            "user": {"id": user.id, "email": user.email, "display_name": user.display_name,
                     "timezone": user.timezone, "google_linked": bool(user.google_sub)}}


@router.get("/mode")
def mode():
    return {"mode": get_settings().auth_mode}


@router.post("/register", status_code=201)
def register(body: Credentials, db: DB):
    user = db.scalar(select(User).where(User.auth_subject == body.email))
    if user is not None and user.password_hash:
        raise HTTPException(409, "An account with this email already exists; sign in instead.")
    if user is not None and user.google_sub:  # never let a password be set on a Google account
        raise HTTPException(409, "This email signs in with Google. Use Continue with Google.")
    if user is not None and get_settings().auth_mode != "dev":
        raise HTTPException(409, "An account with this email already exists.")
    if user is None:  # in dev mode an existing header-only user can claim its account by setting a password
        user = User(auth_subject=body.email, email=body.email,
                    timezone=body.timezone if body.timezone and valid_timezone(body.timezone) else "UTC")
        db.add(user)
    user.password_hash = auth.hash_password(body.password)
    if body.name and body.name.strip():
        user.display_name = body.name.strip()
    db.commit()
    return _out(user)


@router.post("/login")
def login(body: Login, db: DB):
    try:
        auth.check_attempts(body.email)
    except auth.AuthError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None
    user = db.scalar(select(User).where(User.auth_subject == body.email))
    if user is None or not auth.verify_password(body.password, user.password_hash):
        auth.record_failure(body.email)
        raise HTTPException(401, "Email or password is incorrect.")
    return _out(user)


@router.post("/logout-all")
def logout_all(user: CurrentUser, db: DB):
    user.token_version = (user.token_version or 0) + 1
    db.commit()
    return {"signed_out": True}


# ── Sign in with Google (OpenID Connect) ───────────────────────────────────


class GoogleHandoff(BaseModel):
    code: str = Field(min_length=10, max_length=200)
    client_key: str = Field(min_length=32, max_length=128)


class GoogleLink(GoogleHandoff):
    password: str = Field(min_length=1, max_length=200)
    confirm: bool = Field(False, description="Must be true: the user confirmed linking Google to this account")


def _signin_guard(fn, *args):
    try:
        return fn(*args)
    except gs.SignInError as exc:
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)}) from None


@router.get("/google/config")
def google_config():
    """Whether the button should work, and where the browser starts the flow."""
    s = get_settings()
    parts = urlsplit(s.google_login_callback)
    return {"enabled": s.google_signin_configured, "start_url": f"{parts.scheme}://{parts.netloc}{gs.COOKIE_PATH}/start"}


@router.post("/google/complete")
def google_complete(body: GoogleHandoff, db: DB):
    """Trade the one-time code from the redirect for a session (or learn that linking is needed)."""
    outcome = _signin_guard(gs.redeem, db, body.code, body.client_key)
    if outcome.status == "signed_in":
        return {"status": "signed_in", **_out(outcome.user)}
    return {"status": "link_required", "email": outcome.flow.google_email, "google_name": outcome.flow.google_name}


@router.post("/google/link")
def google_link(body: GoogleLink, db: DB):
    if not body.confirm:
        raise HTTPException(400, {"code": "confirm_required", "message": "Confirm linking Google to this account."})
    return {"status": "signed_in", **_out(_signin_guard(gs.link, db, body.code, body.client_key, body.password))}


@router.post("/google/separate")
def google_separate(body: GoogleHandoff, db: DB):
    return {"status": "signed_in", **_out(_signin_guard(gs.separate_account, db, body.code, body.client_key))}


def _front(fragment: dict[str, str]) -> RedirectResponse:
    # A fragment is never sent to a server or in Referer headers.
    resp = RedirectResponse(f"{get_settings().frontend_url.rstrip('/')}/#{urlencode(fragment)}", 302)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@login_router.get(gs.COOKIE_PATH + "/start")
def google_start(db: DB, client_key: str = "", tz: str = ""):
    try:
        url, browser = gs.start(db, client_key, tz)
    except gs.SignInError as exc:
        return _front({"google_error": exc.code})
    resp = RedirectResponse(url, 302)
    resp.headers["Cache-Control"] = "no-store"
    resp.set_cookie(gs.COOKIE, browser, max_age=gs.FLOW_TTL, path=gs.COOKIE_PATH, httponly=True,
                    samesite="lax", secure=get_settings().google_login_callback.startswith("https://"))
    return resp


@login_router.get(gs.COOKIE_PATH + "/callback")
def google_callback(request: Request, db: DB, state: str = "", code: str = "", error: str = ""):
    if error:  # e.g. access_denied when the user cancels on Google's page
        resp = _front({"google_error": "cancelled" if error == "access_denied" else "google_error"})
    elif not state or not code:
        resp = _front({"google_error": "invalid_request"})
    else:
        try:
            handoff = gs.complete_callback(db, state, code, request.cookies.get(gs.COOKIE))
            resp = _front({"google_code": handoff})
        except gs.SignInError as exc:
            log.info("Google sign-in refused: %s", exc.code)  # codes only; never tokens or emails
            resp = _front({"google_error": exc.code})
        except httpx.HTTPError as exc:
            log.warning("Google sign-in: Google unreachable (%s)", type(exc).__name__)
            resp = _front({"google_error": "google_unavailable"})
    resp.delete_cookie(gs.COOKIE, path=gs.COOKIE_PATH)
    return resp
