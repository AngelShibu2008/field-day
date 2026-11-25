"""Google Calendar event import → commitments (FakeGoogle; no real Google calls)."""

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa

from backend.services import google_calendar as gc

from .fake_google import FakeGoogle
from .test_api import setup_user

TZ = ZoneInfo("America/Los_Angeles")


@pytest.fixture
def google():
    return FakeGoogle().install()


def connect_import(api, h, google):
    url = api.get("/api/calendar/connect", params={"import_events": True}, headers=h).json()["authorization_url"]
    scopes = parse_qs(urlparse(url).query)["scope"][0].split()
    assert gc.SCOPE_EVENTS_READ in scopes and gc.SCOPE_FREEBUSY in scopes and gc.SCOPE_EVENTS not in scopes
    state = parse_qs(urlparse(url).query)["state"][0]
    r = api.get("/auth/google/callback", params={"state": state, "code": "good-code-import"}, follow_redirects=False)
    assert r.headers["location"].endswith("?calendar=connected")


def day(offset: int):
    return datetime.now(TZ).date() + timedelta(days=offset)


def at(d, hh, mm=0):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=TZ).isoformat()


def ev(eid, start, end, title="Event", **kw):
    return {"id": eid, "status": "confirmed", "summary": title, "start": {"dateTime": start}, "end": {"dateTime": end},
            "updated": "2026-11-24T00:00:00Z", **kw}


def commitments(api, h):
    return [e for e in api.get("/api/availability", headers=h).json()["exceptions"] if e["source"] != "manual"]


def windows(api, h, loc, goal):
    body = {"location_id": loc["id"], "goal_id": goal["id"], "include_ineligible": True, "limit": 500}
    return api.post("/api/candidates/generate", json=body, headers=h).json()["candidates"]


def overlaps(w, start, end):
    a, b = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
    return a < datetime.fromisoformat(end) and datetime.fromisoformat(start) < b


def test_import_converts_events_into_commitments_and_constraints(api, user_headers, google, fixture_weather):
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 7, "separate_days": False, "max_sessions_per_day": 6})
    connect_import(api, h, google)
    d1, d2 = day(1), day(2)
    google.calendar_events["primary"] = [
        ev("a", at(d1, 9), at(d1, 11), "Dentist"),
        ev("b", at(d1, 13), at(d1, 14), "Lunch (free)", transparency="transparent"),
        ev("c", at(d1, 15), at(d1, 16), "Declined sync", attendees=[{"self": True, "responseStatus": "declined"}]),
        ev("r_20261126", at(d2, 8), at(d2, 9), "Standup", recurringEventId="r"),
        {"id": "allday", "status": "confirmed", "summary": "Holiday trip", "start": {"date": d2.isoformat()},
         "end": {"date": (d2 + timedelta(days=1)).isoformat()}},
        {"id": "x", "status": "cancelled"},
    ]
    google.calendar_events["team@example.com"] = [ev("t1", at(d1, 16, 30), at(d1, 17, 30), "Team sync")]
    assert api.put("/api/calendar/calendars", json={"calendars": ["primary", "team@example.com"]}, headers=h).status_code == 200
    r = api.post("/api/calendar/sync", json={}, headers=h).json()
    assert r["mode"] == "events" and r["added"] == 6 and r["calendars"] == ["primary", "team@example.com"]

    items = {c["title"]: c for c in commitments(api, h)}
    assert set(items) == {"Dentist", "Lunch (free)", "Declined sync", "Standup", "Holiday trip", "Team sync"}
    assert items["Dentist"]["blocking"] and items["Dentist"]["start_local"] == "09:00" and items["Dentist"]["end_local"] == "11:00"
    assert not items["Lunch (free)"]["blocking"] and items["Lunch (free)"]["status_detail"] == "marked free"
    assert not items["Declined sync"]["blocking"] and items["Declined sync"]["status_detail"] == "declined"
    assert items["Standup"]["recurring"] and items["Holiday trip"]["all_day"]

    ws = windows(api, h, loc, goal)
    eligible = [w for w in ws if w["eligible"]]
    assert not [w for w in ws if overlaps(w, at(d1, 9), at(d1, 11))]  # blocking → removed from availability
    assert [w for w in eligible if overlaps(w, at(d1, 13), at(d1, 14))]  # transparent → still schedulable
    assert not [w for w in ws if w["start"][:10] == str(d2)]  # all-day blocking event blocks the whole day

    # re-import: no duplicates; an edit moves the event; a deletion removes it
    google.calendar_events["primary"][0] = ev("a", at(d1, 10), at(d1, 12), "Dentist")
    google.calendar_events["team@example.com"] = []
    r2 = api.post("/api/calendar/sync", json={}, headers=h).json()
    assert (r2["added"], r2["updated"], r2["removed"]) == (0, 1, 1)
    titles = [c["title"] for c in commitments(api, h)]
    assert len(titles) == len(set(titles)) == 5
    assert {c["title"]: c for c in commitments(api, h)}["Dentist"]["start_local"] == "10:00"


def test_exclusion_and_read_only_imported_commitments(api, user_headers, google, fixture_weather):
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 7, "separate_days": False, "max_sessions_per_day": 6})
    connect_import(api, h, google)
    d1 = day(1)
    google.calendar_events["primary"] = [ev("a", at(d1, 9), at(d1, 11), "Optional meetup")]
    api.post("/api/calendar/sync", json={}, headers=h)
    item = commitments(api, h)[0]
    assert api.put(f"/api/availability/exceptions/{item['id']}",
                   json={"date": item["date"], "start_local": "09:00", "end_local": "10:00", "kind": "blocked"}, headers=h).status_code == 409
    assert api.delete(f"/api/availability/exceptions/{item['id']}", headers=h).status_code == 409
    assert not [w for w in windows(api, h, loc, goal) if overlaps(w, at(d1, 9), at(d1, 11))]
    assert api.patch(f"/api/availability/exceptions/{item['id']}", json={"excluded": True}, headers=h).json()["excluded"]
    assert [w for w in windows(api, h, loc, goal) if w["eligible"] and overlaps(w, at(d1, 9), at(d1, 11))]
    # the exclusion survives re-import
    api.post("/api/calendar/sync", json={}, headers=h)
    assert commitments(api, h)[0]["excluded"] is True


def test_failed_calendar_keeps_last_snapshot(api, user_headers, google, fixture_weather):
    h = user_headers
    setup_user(api, h)
    connect_import(api, h, google)
    d1 = day(1)
    google.calendar_events["primary"] = [ev("a", at(d1, 9), at(d1, 10), "Keep me")]
    api.post("/api/calendar/sync", json={}, headers=h)
    google.failing_calendars.add("primary")
    google.calendar_events["primary"] = []
    r = api.post("/api/calendar/sync", json={}, headers=h)
    assert r.status_code == 502 and "kept" in r.json()["detail"]
    assert [c["title"] for c in commitments(api, h)] == ["Keep me"]
    status = api.get("/api/calendar/status", headers=h).json()
    assert status["can_import_events"] and status["last_error"]


def test_calendar_change_detects_conflict_and_proposes_replan(api, user_headers, google, fixture_weather):
    h = user_headers
    loc, goal = setup_user(api, h)
    connect_import(api, h, google)
    api.post("/api/calendar/sync", json={}, headers=h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    s0 = plan["sessions"][0]
    google.calendar_events["primary"] = [ev("new", s0["start"], s0["end"], "Surprise meeting")]
    r = api.post("/api/calendar/sync", json={}, headers=h).json()
    assert r["changed"] and r["conflicts"] and r["conflicts"][0]["session_id"] == s0["id"]
    rp = r["replans"][0]
    assert rp["decision"] == "proposed" and rp["trigger"] == "calendar" and rp["safety_violations"]
    proposed = api.get(f"/api/plans/{rp['proposed_plan_id']}", headers=h).json()
    assert proposed["status"] == "proposed" and s0["start"] not in {s["start"] for s in proposed["sessions"]}
    assert api.get(f"/api/plans/{plan['id']}", headers=h).json()["status"] == "accepted"  # untouched until accepted
    assert not google.events  # Google events are never written by import


def test_freebusy_fallback_then_import_supersedes(api, user_headers, google, fixture_weather):
    h = user_headers
    setup_user(api, h)
    url = api.get("/api/calendar/connect", headers=h).json()["authorization_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    api.get("/auth/google/callback", params={"state": state, "code": "good-code"}, follow_redirects=False)
    d1 = day(1)
    google.busy = [{"start": datetime.fromisoformat(at(d1, 9)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                    "end": datetime.fromisoformat(at(d1, 10)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}]
    r = api.post("/api/calendar/sync", json={}, headers=h).json()
    assert r["mode"] == "freebusy"
    busy = commitments(api, h)
    assert len(busy) == 1 and busy[0]["source"] == "google_busy" and busy[0]["title"] is None
    connect_import(api, h, google)
    google.calendar_events["primary"] = [ev("a", at(d1, 9), at(d1, 10), "Real title")]
    r = api.post("/api/calendar/sync", json={}, headers=h).json()
    assert r["mode"] == "events"
    assert [(c["source"], c["title"]) for c in commitments(api, h)] == [("google", "Real title")]
    assert api.delete("/api/calendar/connection", headers=h).status_code == 204
    assert commitments(api, h) == []  # disconnect removes imported data


def test_calendar_list(api, user_headers, google):
    h = user_headers
    setup_user(api, h)
    connect_import(api, h, google)
    cals = api.get("/api/calendar/calendars", headers=h).json()
    assert {c["id"] for c in cals} == {"me@example.com", "team@example.com"}
    assert next(c for c in cals if c["primary"])["selected"]


def test_ensure_schema_adds_quoted_string_defaults(tmp_path):
    from backend.db import ensure_schema

    eng = sa.create_engine(f"sqlite:///{tmp_path}/legacy.db")
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE availability_exceptions (id INTEGER PRIMARY KEY, user_id INTEGER, date DATE, "
                          "start_local VARCHAR(5), end_local VARCHAR(5), kind VARCHAR(16), note VARCHAR(255))"))
        c.execute(sa.text("INSERT INTO availability_exceptions (user_id, date, start_local, end_local, kind) VALUES (1, '2026-11-25', '09:00', '10:00', 'blocked')"))
    stmts = ensure_schema(eng)
    assert any("\"source\"" in s and "DEFAULT 'manual'" in s for s in stmts)
    with eng.begin() as c:
        row = c.execute(sa.text("SELECT source, blocking, excluded FROM availability_exceptions")).one()
    assert tuple(row) == ("manual", 1, 0)


def test_unified_timeline_merges_commitments_and_sessions(api, user_headers, google, fixture_weather):
    h = user_headers
    loc, goal = setup_user(api, h)
    connect_import(api, h, google)
    d1 = day(1)
    google.calendar_events["primary"] = [ev("a", at(d1, 9), at(d1, 10), "Dentist")]
    api.post("/api/calendar/sync", json={}, headers=h)
    api.post("/api/availability/exceptions", json={"date": str(d1), "start_local": "12:00", "end_local": "13:00",
                                                   "kind": "blocked", "note": "Lunch with Sam"}, headers=h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    tl = api.get("/api/timeline", headers=h).json()
    kinds = {(i["type"], i.get("source")) for i in tl["items"]}
    assert ("commitment", "google") in kinds and ("commitment", "manual") in kinds and ("session", None) in kinds
    titles = {i["title"] for i in tl["items"] if i["type"] == "commitment"}
    assert {"Dentist", "Lunch with Sam"} <= titles
    sessions = [i for i in tl["items"] if i["type"] == "session"]
    assert len(sessions) == len(plan["sessions"]) and all(s["suggested"] for s in sessions)
    epochs = [i["start_epoch"] for i in tl["items"]]
    assert epochs == sorted(epochs)
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    assert not any(i["suggested"] for i in api.get("/api/timeline", headers=h).json()["items"] if i["type"] == "session")


def test_background_calendar_sync_picks_up_changes(api, user_headers, google, fixture_weather):
    from backend.services import replan

    h = user_headers
    setup_user(api, h)
    connect_import(api, h, google)
    api.post("/api/calendar/sync", json={}, headers=h)
    google.calendar_events["primary"] = [ev("bg", at(day(1), 9), at(day(1), 10), "Added later")]
    from sqlalchemy import select

    from backend.db import SessionLocal
    from backend.models import User

    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.auth_subject == h["X-User-Id"]))
    assert not [r for r in replan.calendar_tick() if r["user_id"] == uid]  # synced moments ago: not due yet
    mine = [r for r in replan.calendar_tick(now=datetime.now(timezone.utc).timestamp() + 3600) if r["user_id"] == uid]
    assert mine and mine[0]["changed"]
    assert "Added later" in [c["title"] for c in commitments(api, h)]
