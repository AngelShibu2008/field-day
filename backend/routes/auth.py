"""Accounts: register, log in, sign out everywhere, auth mode."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from ..config import get_settings
from ..deps import DB, CurrentUser, valid_timezone
from ..models import User
from ..services import auth

router = APIRouter(prefix="/api/auth")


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
                     "timezone": user.timezone}}


@router.get("/mode")
def mode():
    return {"mode": get_settings().auth_mode}


@router.post("/register", status_code=201)
def register(body: Credentials, db: DB):
    user = db.scalar(select(User).where(User.auth_subject == body.email))
    if user is not None and user.password_hash:
        raise HTTPException(409, "An account with this email already exists; sign in instead.")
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
