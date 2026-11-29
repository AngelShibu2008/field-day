"""Accounts and session tokens; dev header mode vs token mode."""

import time
import uuid

from sqlalchemy import select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.models import User
from backend.services import auth


def creds(email=None, password="correct horse battery"):
    return {"email": email or f"u{uuid.uuid4().hex[:8]}@example.com", "password": password}


def test_register_login_and_bearer_access(api):
    body = creds()
    r = api.post("/api/auth/register", json=body)
    assert r.status_code == 201 and r.json()["token"]
    assert api.post("/api/auth/register", json=body).status_code == 409
    tok = api.post("/api/auth/login", json=body).json()["token"]
    me = api.get("/api/me", headers={"Authorization": f"Bearer {tok}"}).json()
    assert me["auth_subject"] == body["email"]
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.auth_subject == body["email"]))
        assert u.password_hash.startswith("scrypt$") and body["password"] not in u.password_hash


def test_wrong_password_and_attempt_limit(api):
    body = creds()
    api.post("/api/auth/register", json=body)
    for _ in range(5):
        assert api.post("/api/auth/login", json={**body, "password": "wrong-password"}).status_code == 401
    assert api.post("/api/auth/login", json=body).status_code == 429


def test_tampered_expired_and_revoked_tokens(api, monkeypatch):
    body = creds()
    tok = api.post("/api/auth/register", json=body).json()["token"]
    payload, sig = tok.split(".")
    bad = payload + "." + ("A" if sig[0] != "A" else "B") + sig[1:]
    assert api.get("/api/me", headers={"Authorization": f"Bearer {bad}"}).status_code == 401
    h = {"Authorization": f"Bearer {tok}"}
    assert api.post("/api/auth/logout-all", headers=h).status_code == 200
    assert api.get("/api/me", headers=h).status_code == 401  # signed out everywhere
    monkeypatch.setattr(get_settings(), "session_ttl_hours", 1)
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.auth_subject == body["email"]))
        expired = auth.issue_token(u.id, u.token_version)
    monkeypatch.setattr(time, "time", lambda: 10**10)
    assert api.get("/api/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401


def test_token_mode_rejects_dev_header(api, monkeypatch, user_headers):
    monkeypatch.setattr(get_settings(), "auth_mode", "token")
    assert api.get("/api/me", headers=user_headers).status_code == 401
    assert api.get("/api/auth/mode").json()["mode"] == "token"
    tok = api.post("/api/auth/register", json=creds()).json()["token"]
    assert api.get("/api/me", headers={"Authorization": f"Bearer {tok}"}).status_code == 200


def test_token_encryption_key_rotation(monkeypatch):
    from cryptography.fernet import Fernet

    from backend.services import crypto

    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setattr(get_settings(), "token_encryption_key", old)
    crypto._fernet.cache_clear()
    secret = crypto.encrypt("refresh-token")
    monkeypatch.setattr(get_settings(), "token_encryption_key", f"{new},{old}")
    crypto._fernet.cache_clear()
    assert crypto.decrypt(secret) == "refresh-token"
    rotated = crypto.rotate(secret)
    monkeypatch.setattr(get_settings(), "token_encryption_key", new)
    crypto._fernet.cache_clear()
    assert crypto.decrypt(rotated) == "refresh-token"
    crypto._fernet.cache_clear()
