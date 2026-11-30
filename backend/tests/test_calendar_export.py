"""Google Calendar export: preview first, confirmed writes, no duplicates, no self-conflicts.

Runs against FakeGoogle (request/response shapes only) and SYNTHETIC weather.
"""

from datetime import datetime

import pytest

from .fake_google import FakeGoogle
from .test_api import setup_user
from .test_calendar import connect
from .test_calendar_import import connect_import


@pytest.fixture
def google():
    return FakeGoogle().install()


def accepted_plan(api, h, goal=None):
    loc, g = setup_user(api, h, goal or {"duration_minutes": 30, "sessions_per_week": 3})
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": g["id"]}, headers=h).json()
    assert api.post(f"/api/plans/{plan['id']}/accept", headers=h).status_code == 200
    return plan


def preview(api, h, plan_id, **body):
    r = api.post("/api/calendar/export/preview", json={"plan_id": plan_id, **body}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def export(api, h, plan_id, **body):
    return api.post("/api/calendar/export", json={"plan_id": plan_id, "confirm": True, **body}, headers=h)


def test_preview_changes_nothing_and_export_needs_confirmation(api, user_headers, google):
    h = user_headers
    connect(api, h, google, write=True)
    plan = accepted_plan(api, h)
    p = preview(api, h, plan["id"])
    assert p["can_write"] and p["summary"]["create"] == len(plan["sessions"])
    e = p["events"][0]
    assert e["summary"].startswith("Running") and e["start_local"] and "Sunpocket" in e["description"]
    assert google.events == {}  # preview never writes
    assert api.post("/api/calendar/export", json={"plan_id": plan["id"]}, headers=h).status_code == 400
    r = export(api, h, plan["id"])
    assert r.status_code == 200 and r.json()["applied"]["created"] == len(plan["sessions"])
    assert len(google.events) == len(plan["sessions"])


def test_exporting_selected_sessions_only(api, user_headers, google):
    h = user_headers
    connect(api, h, google, write=True)
    plan = accepted_plan(api, h)
    first = plan["sessions"][0]["id"]
    assert [e["session_id"] for e in preview(api, h, plan["id"], session_ids=[first])["events"]] == [first]
    export(api, h, plan["id"], session_ids=[first])
    assert len(google.events) == 1
    p = preview(api, h, plan["id"])
    assert p["summary"] == {"create": len(plan["sessions"]) - 1, "update": 0, "unchanged": 1}


def test_repeat_export_creates_no_duplicates_and_moves_update(api, user_headers, google):
    h = user_headers
    connect(api, h, google, write=True)
    plan = accepted_plan(api, h)
    export(api, h, plan["id"])
    again = export(api, h, plan["id"]).json()
    assert again["applied"]["created"] == 0 and len(google.events) == len(plan["sessions"])
    s0 = plan["sessions"][0]
    alt = s0["alternatives"][0]
    api.patch(f"/api/sessions/{s0['id']}", json={"candidate_id": alt["id"]}, headers=h)
    p = preview(api, h, plan["id"])
    assert [e["action"] for e in p["events"] if e["session_id"] == s0["id"]] == ["update"]
    export(api, h, plan["id"])
    moved = next(ev for ev in google.events.values() if ev["extendedProperties"]["private"]["fieldday_session"] == str(s0["id"]))
    assert moved["start"]["dateTime"] == alt["start"]


def test_new_plan_version_reuses_events_and_offers_stale_removal(api, user_headers, google, fixture_weather):
    h = user_headers
    connect(api, h, google, write=True)
    plan = accepted_plan(api, h)
    export(api, h, plan["id"])
    new = api.post(f"/api/plans/{plan['id']}/refresh", headers=h).json()
    api.post(f"/api/plans/{new['id']}/accept", headers=h)
    p = preview(api, h, new["id"])
    same = {(s["start"], s["end"]) for s in plan["sessions"]} & {(s["start"], s["end"]) for s in new["sessions"]}
    reused = [e for e in p["events"] if (e["start_local"], e["end_local"]) in same]
    assert reused and all(e["action"] == "update" for e in reused)  # same time: reuse, never a 2nd event
    r = export(api, h, new["id"], remove_event_ids=[x["event_id"] for x in p["stale"]]).json()
    assert len(google.events) == len(new["sessions"])  # exactly one event per current session
    assert r["applied"]["removed"] == len(p["stale"])


def test_stale_removal_is_limited_to_app_events_from_the_preview(api, user_headers, google):
    h = user_headers
    connect(api, h, google, write=True)
    plan = accepted_plan(api, h)
    r = export(api, h, plan["id"], remove_event_ids=["someone-elses-event"])
    assert r.status_code == 400


def test_permission_and_plan_status_are_checked(api, user_headers, google):
    h = user_headers
    loc, g = setup_user(api, h)
    draft = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": g["id"]}, headers=h).json()
    p = preview(api, h, draft["id"])
    assert p["connected"] is False and p["summary"]["create"] == len(draft["sessions"])  # preview still works
    assert export(api, h, draft["id"]).status_code == 409  # not accepted
    api.post(f"/api/plans/{draft['id']}/accept", headers=h)
    assert export(api, h, draft["id"]).status_code == 409  # not connected
    connect(api, h, google)  # read-only (freeBusy)
    assert preview(api, h, draft["id"])["can_write"] is False
    assert export(api, h, draft["id"]).status_code == 403
    assert google.events == {}


def test_exported_events_never_conflict_with_their_own_sessions(api, user_headers, google):
    h = user_headers
    connect(api, h, google, write=True)
    plan = accepted_plan(api, h)
    export(api, h, plan["id"])
    # freeBusy now reports the exported sessions as busy …
    google.busy = [{"start": ev["start"]["dateTime"], "end": ev["end"]["dateTime"]} for ev in google.events.values()]
    assert api.post("/api/calendar/sync", json={}, headers=h).status_code == 200
    assert api.get("/api/calendar/conflicts", headers=h).json()["conflicts"] == []
    commitments = api.get("/api/availability", headers=h).json()["exceptions"]
    assert not [c for c in commitments if c.get("source") == "google_busy"]
    # … and event import sees them too (with our private property)
    connect_import(api, h, google)  # adds read access to event details (write is kept)
    google.calendar_events["primary"] = list(google.events.values())
    r = api.post("/api/calendar/import", json={}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["own_skipped"] == len(plan["sessions"]) and r.json()["added"] == 0
    assert api.get("/api/calendar/conflicts", headers=h).json()["conflicts"] == []


def test_a_real_overlapping_meeting_is_still_a_conflict(api, user_headers, google):
    h = user_headers
    connect(api, h, google, write=True)
    plan = accepted_plan(api, h)
    export(api, h, plan["id"])
    s = datetime.fromisoformat(plan["sessions"][0]["start"])
    ev = next(iter(google.events.values()))
    meeting = {"start": s.replace(minute=0).isoformat(), "end": (s.replace(minute=0)).replace(hour=s.hour + 1).isoformat()}
    google.busy = [{"start": ev["start"]["dateTime"], "end": ev["end"]["dateTime"]}, meeting]
    api.post("/api/calendar/sync", json={}, headers=h)
    assert api.get("/api/calendar/conflicts", headers=h).json()["conflicts"]
