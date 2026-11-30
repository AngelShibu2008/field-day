"""Sign in with Google (OpenID Connect): flow, ID-token verification, account linking, separation
from Google Calendar. Google is FAKE (fake_google_oidc) but signs real RS256 tokens."""

import secrets
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select, text

from backend.config import get_settings
from backend.db import SessionLocal, engine
from backend.models import CalendarConnection, GoogleSignInFlow, User
from backend.services import google_signin as gs

from .fake_google_oidc import FakeGoogleOIDC

TZ = "America/Los_Angeles"


@pytest.fixture
def oidc():
    fake = FakeGoogleOIDC().install()
    yield fake
    gs.set_transport(None)


def person(**extra):
    sub = str(uuid.uuid4().int)[:21]
    return {"sub": sub, "email": f"g{sub[:8]}@gmail.example", "email_verified": True, "name": "Gina Google", **extra}


def start(api, oidc, client_key):
    r = api.get(gs.COOKIE_PATH + "/start", params={"client_key": client_key, "tz": TZ}, follow_redirects=False)
    assert r.status_code == 302, r.text
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    oidc.nonce, oidc.challenge = q.get("nonce"), q.get("code_challenge")
    return r, q


def callback(api, state, code="oidc-code"):
    r = api.get(gs.COOKIE_PATH + "/callback", params={"state": state, "code": code}, follow_redirects=False)
    assert r.status_code == 302
    loc = urlsplit(r.headers["location"])
    assert not loc.query  # results travel in the fragment only
    return {k: v[0] for k, v in parse_qs(loc.fragment).items()}


def google_flow(api, oidc, claims, client_key=None):
    client_key = client_key or secrets.token_urlsafe(32)
    oidc.claims = claims
    _, q = start(api, oidc, client_key)
    return callback(api, q["state"]), client_key


def complete(api, code, client_key):
    return api.post("/api/auth/google/complete", json={"code": code, "client_key": client_key})


def sign_in(api, oidc, claims):
    frag, key = google_flow(api, oidc, claims)
    assert "google_code" in frag, frag
    r = complete(api, frag["google_code"], key)
    assert r.status_code == 200, r.text
    return r.json()


def bearer(body):
    return {"Authorization": f"Bearer {body['token']}"}


def users_with_sub(sub):
    with SessionLocal() as db:
        return db.scalars(select(User).where(User.google_sub == sub)).all()


# ── The flow ───────────────────────────────────────────────────────────────


def test_authorization_request_is_sign_in_only_with_state_nonce_and_pkce(api, oidc):
    r, q = start(api, oidc, secrets.token_urlsafe(32))
    s = get_settings()
    assert r.headers["location"].startswith(gs.AUTH_URL)
    assert q["scope"] == "openid email profile"  # no Calendar scopes
    assert "calendar" not in r.headers["location"] and "access_type" not in q and "include_granted_scopes" not in q
    assert q["redirect_uri"] == s.google_login_callback != s.google_redirect_uri  # own callback, not Calendar's
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert len(q["state"]) >= 40 and len(q["nonce"]) >= 40 and q["state"] != q["nonce"]
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and f"path={gs.COOKIE_PATH}" in cookie
    with SessionLocal() as db:  # secrets are stored hashed / encrypted, never as-is
        flow = db.scalar(select(GoogleSignInFlow).order_by(GoogleSignInFlow.id.desc()))
        assert flow.state_hash != q["state"] and q["state"] not in flow.code_verifier_enc


def test_new_google_user_gets_an_account_and_a_normal_session(api, oidc):
    claims = person()
    body = sign_in(api, oidc, claims)
    assert body["status"] == "signed_in" and body["user"]["display_name"] == "Gina Google" and body["user"]["google_linked"]
    me = api.get("/api/me", headers=bearer(body)).json()
    assert me["auth_subject"] == claims["email"] and me["timezone"] == TZ
    [user] = users_with_sub(claims["sub"])
    assert user.password_hash is None
    # the email can't then be registered again with a password by someone else
    assert api.post("/api/auth/register", json={"email": claims["email"], "password": "takeover123"}).status_code == 409
    # PKCE verifier was sent and the token request went to the login callback
    form = oidc.token_requests[-1]
    assert form["redirect_uri"] == get_settings().google_login_callback and form["code_verifier"]


def test_returning_user_is_found_by_sub_even_if_their_email_changed(api, oidc):
    claims = person()
    first = sign_in(api, oidc, claims)
    h = bearer(first)
    api.post("/api/goals", json={"duration_minutes": 30, "sessions_per_week": 2}, headers=h)
    again = sign_in(api, oidc, {**claims, "email": "renamed@gmail.example"})
    assert again["user"]["id"] == first["user"]["id"]
    assert len(api.get("/api/goals", headers=bearer(again)).json()) == 1  # same data
    assert len(users_with_sub(claims["sub"])) == 1


def test_google_tokens_are_not_stored(api, oidc):
    sign_in(api, oidc, person())
    with engine.connect() as c:
        for table in ("google_signin_flows", "users", "calendar_connections", "oauth_states"):
            dump = repr(c.execute(text(f"SELECT * FROM {table}")).fetchall())
            assert "ACCESS-SECRET" not in dump and "eyJ" not in dump  # no access token, no ID token


def test_sign_in_is_separate_from_google_calendar(api, oidc):
    body = sign_in(api, oidc, person())
    status = api.get("/api/calendar/status", headers=bearer(body)).json()
    assert status["connected"] is False and status["can_write_events"] is False
    with SessionLocal() as db:
        assert db.scalar(select(CalendarConnection).where(CalendarConnection.user_id == body["user"]["id"])) is None


# ── State, browser binding, hand-off ───────────────────────────────────────


def test_state_is_single_use_and_unknown_or_expired_state_is_refused(api, oidc, monkeypatch):
    oidc.claims = person()
    key = secrets.token_urlsafe(32)
    _, q = start(api, oidc, key)
    assert "google_code" in callback(api, q["state"])
    assert callback(api, q["state"]) == {"google_error": "expired"}  # replay
    assert callback(api, "made-up-state") == {"google_error": "expired"}
    _, q = start(api, oidc, key)
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + gs.FLOW_TTL + 5)
    assert callback(api, q["state"]) == {"google_error": "expired"}


def test_callback_from_another_browser_is_refused(api, oidc):
    claims = person()
    oidc.claims = claims
    _, q = start(api, oidc, secrets.token_urlsafe(32))
    api.cookies.clear()  # the victim's browser never started this flow (login CSRF)
    assert callback(api, q["state"]) == {"google_error": "browser_mismatch"}
    assert users_with_sub(claims["sub"]) == [] and oidc.token_requests == []  # the code was never redeemed


def test_handoff_code_needs_the_starting_tab_and_works_once(api, oidc, monkeypatch):
    frag, key = google_flow(api, oidc, person())
    code = frag["google_code"]
    assert complete(api, code, secrets.token_urlsafe(32)).status_code == 400  # someone else's tab
    assert complete(api, code, key).status_code == 200
    assert complete(api, code, key).status_code == 400  # single use
    frag, key = google_flow(api, oidc, person())
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + gs.RESULT_TTL + 5)
    assert complete(api, frag["google_code"], key).status_code == 400  # expired


def test_cancel_and_bad_requests_return_to_the_app_with_an_error(api, oidc):
    r = api.get(gs.COOKIE_PATH + "/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert r.headers["location"].endswith("#google_error=cancelled")
    r = api.get(gs.COOKIE_PATH + "/start", params={"client_key": "short"}, follow_redirects=False)
    assert r.headers["location"].endswith("#google_error=invalid_request")
    oidc.token_status = 400
    assert google_flow(api, oidc, person())[0] == {"google_error": "token_exchange"}


def test_not_configured(api, oidc, monkeypatch):
    monkeypatch.setattr(get_settings(), "google_client_secret", "")
    assert api.get("/api/auth/google/config").json()["enabled"] is False
    r = api.get(gs.COOKIE_PATH + "/start", params={"client_key": secrets.token_urlsafe(32)}, follow_redirects=False)
    assert r.headers["location"].endswith("#google_error=not_configured")


def test_config_points_the_browser_at_the_api_host(api):
    cfg = api.get("/api/auth/google/config").json()
    assert cfg == {"enabled": True, "start_url": "http://localhost:8000/auth/google/login/start"}


# ── ID token verification ──────────────────────────────────────────────────


@pytest.mark.parametrize("tamper", ["aud", "azp", "iss", "expired", "nonce", "no_nonce", "signature", "unknown_kid", "hs256", "none"])
def test_bad_id_tokens_are_refused(api, oidc, tamper):
    claims = person()
    oidc.tamper = tamper
    assert google_flow(api, oidc, claims)[0] == {"google_error": "invalid_token"}
    assert users_with_sub(claims["sub"]) == []


def test_signing_keys_are_cached(api, oidc):
    sign_in(api, oidc, person())
    sign_in(api, oidc, person())
    assert oidc.jwks_requests == 1


# ── Existing email/password accounts ───────────────────────────────────────


def password_account(api, email):
    body = api.post("/api/auth/register", json={"email": email, "password": "mypassword1", "name": "Pat"}).json()
    h = bearer(body)
    api.post("/api/goals", json={"duration_minutes": 45, "sessions_per_week": 3}, headers=h)
    return body["user"]["id"], h


def test_linking_needs_the_password_and_confirmation_and_keeps_the_data(api, oidc):
    claims = person()
    uid, _ = password_account(api, claims["email"])
    frag, key = google_flow(api, oidc, claims)
    code = frag["google_code"]
    r = complete(api, code, key)
    assert r.json() == {"status": "link_required", "email": claims["email"], "google_name": "Gina Google"}
    assert "token" not in r.json() and users_with_sub(claims["sub"]) == []  # nothing linked yet
    link = {"code": code, "client_key": key, "password": "mypassword1"}
    assert api.post("/api/auth/google/link", json=link).status_code == 400  # not confirmed
    assert api.post("/api/auth/google/link", json={**link, "password": "wrong", "confirm": True}).status_code == 401
    assert api.post("/api/auth/google/link", json={**link, "client_key": secrets.token_urlsafe(32), "confirm": True}).status_code == 400
    r = api.post("/api/auth/google/link", json={**link, "confirm": True})
    assert r.status_code == 200 and r.json()["user"]["id"] == uid
    assert api.get("/api/goals", headers=bearer(r.json())).json()[0]["duration_minutes"] == 45  # data kept
    assert [u.id for u in users_with_sub(claims["sub"])] == [uid]
    # afterwards Google signs straight in, and the password still works
    assert sign_in(api, oidc, claims)["user"]["id"] == uid
    assert api.post("/api/auth/login", json={"email": claims["email"], "password": "mypassword1"}).status_code == 200


def test_link_password_attempts_are_limited(api, oidc):
    claims = person()
    password_account(api, claims["email"])
    frag, key = google_flow(api, oidc, claims)
    complete(api, frag["google_code"], key)
    bad = {"code": frag["google_code"], "client_key": key, "password": "nope", "confirm": True}
    for _ in range(5):
        assert api.post("/api/auth/google/link", json=bad).status_code == 401
    assert api.post("/api/auth/google/link", json={**bad, "password": "mypassword1"}).status_code == 429


def test_unverified_google_email_never_links(api, oidc):
    claims = person(email_verified=False)
    uid, _ = password_account(api, claims["email"])
    body = sign_in(api, oidc, claims)
    assert body["user"]["id"] != uid and body["user"]["email"] is None
    me = api.get("/api/me", headers=bearer(body)).json()
    assert me["auth_subject"] == f"google:{claims['sub']}"
    with SessionLocal() as db:
        assert db.get(User, uid).google_sub is None


def test_account_linked_to_another_google_account_is_refused(api, oidc):
    claims = person()
    sign_in(api, oidc, claims)  # account for this email now belongs to Google account A
    other = {**person(), "email": claims["email"]}  # Google account B with the same email
    assert google_flow(api, oidc, other)[0] == {"google_error": "linked_elsewhere"}


def test_choosing_a_separate_account_instead_of_linking(api, oidc):
    claims = person()
    uid, _ = password_account(api, claims["email"])
    frag, key = google_flow(api, oidc, claims)
    complete(api, frag["google_code"], key)
    r = api.post("/api/auth/google/separate", json={"code": frag["google_code"], "client_key": key})
    assert r.status_code == 200 and r.json()["user"]["id"] != uid
    assert api.get("/api/goals", headers=bearer(r.json())).json() == []
    with SessionLocal() as db:
        assert db.get(User, uid).google_sub is None  # the password account is untouched
    assert sign_in(api, oidc, claims)["user"]["id"] == r.json()["user"]["id"]


def test_signing_out_everywhere_also_ends_google_sessions(api, oidc):
    body = sign_in(api, oidc, person())
    h = bearer(body)
    assert api.post("/api/auth/logout-all", headers=h).status_code == 200
    assert api.get("/api/me", headers=h).status_code == 401
