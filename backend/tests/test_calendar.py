"""Google Calendar OAuth, freeBusy and event writes against the FakeGoogle server."""

import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from backend.db import SessionLocal
from backend.models import CalendarBusyInterval, CalendarConnection, OAuthState, User
from backend.services import google_calendar as gc

from .fake_google import FakeGoogle
from .test_api import setup_user

TZ = ZoneInfo("America/Los_Angeles")


@pytest.fixture
def google():
    return FakeGoogle().install()


def conn_of(db, h):
    user = db.scalar(select(User).where(User.auth_subject == h["X-User-Id"]))
    return db.scalar(select(CalendarConnection).where(CalendarConnection.user_id == user.id)), user


def connect(api, h, google, write=False):
    if write:
        google.granted = [gc.SCOPE_FREEBUSY, gc.SCOPE_EVENTS]
    url = api.get("/api/calendar/connect", params={"write": write}, headers=h).json()["authorization_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    r = api.get("/auth/google/callback", params={"state": state, "code": "good-code"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].endswith("?calendar=connected"), r.headers["location"]
    return url, state


def test_authorization_url_uses_least_privilege_pkce_and_offline_access(api, user_headers, google):
    url, _ = connect(api, user_headers, google)
    q = parse_qs(urlparse(url).query)
    assert q["scope"] == [gc.SCOPE_FREEBUSY]
    assert q["code_challenge_method"] == ["S256"] and len(q["code_challenge"][0]) == 43
    assert q["access_type"] == ["offline"] and q["include_granted_scopes"] == ["true"]
    assert q["redirect_uri"] == ["http://localhost:8000/auth/google/callback"]
    assert google.last_verifier and len(google.last_verifier) >= 43  # verifier sent on exchange
    write_url = api.get("/api/calendar/connect", params={"write": True}, headers=user_headers).json()["authorization_url"]
    assert gc.SCOPE_EVENTS in parse_qs(urlparse(write_url).query)["scope"][0]


def test_state_is_single_use_and_bound_to_expiry(api, user_headers, google):
    _, state = connect(api, user_headers, google)
    reuse = api.get("/auth/google/callback", params={"state": state, "code": "good-code"}, follow_redirects=False)
    assert "calendar=error" in reuse.headers["location"]
    forged = api.get("/auth/google/callback", params={"state": "forged", "code": "good-code"}, follow_redirects=False)
    assert "calendar=error" in forged.headers["location"]
    url = api.get("/api/calendar/connect", headers=user_headers).json()["authorization_url"]
    fresh = parse_qs(urlparse(url).query)["state"][0]
    with SessionLocal() as db:
        row = db.scalar(select(OAuthState).where(OAuthState.state_hash == gc._sha256(fresh)))
        row.expires_at = int(time.time()) - 1
        db.commit()
    expired = api.get("/auth/google/callback", params={"state": fresh, "code": "good-code"}, follow_redirects=False)
    assert "calendar=error" in expired.headers["location"]
    denied = api.get("/auth/google/callback", params={"error": "access_denied"}, follow_redirects=False)
    assert "calendar=error" in denied.headers["location"]


def test_tokens_are_encrypted_and_never_returned(api, user_headers, google):
    connect(api, user_headers, google)
    with SessionLocal() as db:
        conn, _ = conn_of(db, user_headers)
        assert "SECRET" not in conn.access_token_enc and "SECRET" not in conn.refresh_token_enc
    status = api.get("/api/calendar/status", headers=user_headers)
    assert status.json()["connected"] and status.json()["can_read_availability"]
    assert not status.json()["can_write_events"]
    assert "SECRET" not in status.text and "test-secret" not in status.text


def test_sync_merges_busy_intervals_and_planning_avoids_them(api, user_headers, google, fixture_weather):
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 7, "separate_days": False,
                                    "max_sessions_per_day": 4, "travel_minutes": 15})
    connect(api, h, google)
    tomorrow = datetime.now(TZ).date() + timedelta(days=1)
    def at(hh, mm=0):
        return datetime(tomorrow.year, tomorrow.month, tomorrow.day, hh, mm, tzinfo=TZ).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    google.busy = [{"start": at(9), "end": at(11)}, {"start": at(10), "end": at(12)}, {"start": at(14), "end": at(15)}]
    r = api.post("/api/calendar/sync", json={"days": 7}, headers=h).json()
    assert r["raw_intervals"] == 3 and r["busy_intervals"] == 2  # 9–11 and 10–12 merged
    avail = api.get("/api/calendar/availability", headers=h).json()
    assert [b["start_local"][11:16] for b in avail["busy"]] == ["09:00", "14:00"]

    body = {"location_id": loc["id"], "goal_id": goal["id"], "include_ineligible": True, "limit": 500}
    windows = api.post("/api/candidates/generate", json=body, headers=h).json()["candidates"]
    busy = [(datetime.fromisoformat(at(9)), datetime.fromisoformat(at(12))), (datetime.fromisoformat(at(14)), datetime.fromisoformat(at(15)))]
    for w in windows:
        start, end = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
        for b0, b1 in busy:  # exercise + 15-min travel each way stays clear of busy time
            assert end + timedelta(minutes=15) <= b0 or start - timedelta(minutes=15) >= b1


def test_event_writes_need_confirmation_and_scope_and_are_idempotent(api, user_headers, google):
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    sid = plan["sessions"][0]["id"]
    connect(api, h, google)  # read-only connection
    assert api.post("/api/calendar/events", json={"session_id": sid}, headers=h).status_code == 400
    assert api.post("/api/calendar/events", json={"session_id": sid, "confirm": True}, headers=h).status_code == 403

    connect(api, h, google, write=True)  # incremental authorization
    first = api.post("/api/calendar/events", json={"session_id": sid, "confirm": True}, headers=h).json()
    again = api.post("/api/calendar/events", json={"session_id": sid, "confirm": True}, headers=h).json()
    assert first["created"] and not again["created"] and first["event_id"] == again["event_id"]
    assert len(google.events) == 1
    event = google.events[first["event_id"]]
    assert event["extendedProperties"]["private"]["fieldday_session"] == str(sid)
    assert "attendees" not in event

    assert api.patch(f"/api/calendar/events/{first['event_id']}", json={"confirm": True}, headers=h).status_code == 200
    assert api.delete("/api/calendar/events/someone-elses-event?confirm=true", headers=h).status_code == 404
    assert api.delete(f"/api/calendar/events/{first['event_id']}", headers=h).status_code == 400
    assert api.delete(f"/api/calendar/events/{first['event_id']}?confirm=true", headers=h).status_code == 204
    assert google.events == {}


def test_lost_response_retry_does_not_duplicate(api, user_headers, google):
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    connect(api, h, google, write=True)
    with SessionLocal() as db:
        user_id = conn_of(db, h)[1].id
    sid = plan["sessions"][0]["id"]
    google.events[gc.event_id_for(user_id, sid)] = {"id": "pre-existing"}  # created by a lost earlier attempt
    r = api.post("/api/calendar/events", json={"session_id": sid, "confirm": True}, headers=h)
    assert r.status_code == 201 and len(google.events) == 1


def test_token_refresh_and_reauth(api, user_headers, google):
    h = user_headers
    connect(api, h, google)
    with SessionLocal() as db:
        conn, _ = conn_of(db, h)
        conn.expires_at = int(time.time()) - 10
        db.commit()
    assert api.post("/api/calendar/sync", json={}, headers=h).status_code == 200
    assert google.token_counter == 2  # one exchange + one refresh
    with SessionLocal() as db:
        conn, _ = conn_of(db, h)
        conn.expires_at = int(time.time()) - 10
        db.commit()
    google.refresh_fails = True
    r = api.post("/api/calendar/sync", json={}, headers=h)
    assert r.status_code == 401
    assert api.get("/api/calendar/status", headers=h).json()["status"] == "reauth_required"


def test_disconnect_revokes_and_deletes(api, user_headers, google):
    h = user_headers
    connect(api, h, google)
    google.busy = [{"start": "2030-01-01T10:00:00Z", "end": "2030-01-01T11:00:00Z"}]
    api.post("/api/calendar/sync", json={"days": 7}, headers=h)
    assert api.delete("/api/calendar/connection", headers=h).status_code == 204
    assert google.revoked == ["refresh-SECRET"]
    with SessionLocal() as db:
        conn, user = conn_of(db, h)
        assert conn is None
        assert db.scalars(select(CalendarBusyInterval).where(CalendarBusyInterval.user_id == user.id)).all() == []
    assert api.get("/api/calendar/status", headers=h).json()["connected"] is False


def test_calendar_endpoints_fail_cleanly_when_not_connected(api, user_headers):
    assert api.post("/api/calendar/sync", json={}, headers=user_headers).status_code == 409
    assert api.delete("/api/calendar/connection", headers=user_headers).status_code == 404


def test_event_ids_are_valid_base32hex():
    eid = gc.event_id_for(12, 345)
    assert 5 <= len(eid) <= 1024 and set(eid) <= set("0123456789abcdefghijklmnopqrstuv")
    assert eid == gc.event_id_for(12, 345) != gc.event_id_for(12, 346)
