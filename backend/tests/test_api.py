"""End-to-end API tests against the FIXTURE weather server (no network)."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from backend.db import ensure_schema
from backend.services.optimizer import Constraints, OptCandidate, validate

from .conftest import FAKE_KEY
from .fixtures import TZ, make_forecast


def setup_user(api, h, goal=None, start="06:00", end="20:00"):
    found = api.get("/api/locations/search", params={"q": "Fixture"}, headers=h).json()
    loc = api.post("/api/locations", json={"weatherapi_id": found[0]["weatherapi_id"]}, headers=h).json()
    api.put("/api/availability/rules", json=[{"weekday": d, "start_local": start, "end_local": end} for d in range(7)], headers=h)
    g = api.post("/api/goals", json=goal or {"duration_minutes": 30, "sessions_per_week": 3}, headers=h).json()
    return loc, g


def to_opt(session, before, after):
    s = int(datetime.fromisoformat(session["start"]).timestamp())
    e = int(datetime.fromisoformat(session["end"]).timestamp())
    return OptCandidate(session["id"], s, e, session["start"][:10], 0.0, False, s - before * 60, e + after * 60)


def test_full_flow_generate_explain_accept_export(api, user_headers):
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 45, "sessions_per_week": 3, "prep_minutes": 10, "travel_minutes": 15, "min_gap_minutes": 600})
    r = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h)
    assert r.status_code == 201, r.text
    plan = r.json()
    assert len(plan["sessions"]) == 3
    # schedule satisfies every hard constraint, checked independently of the solver
    sessions = [to_opt(s, 25, 15) for s in plan["sessions"]]
    assert validate(sessions, Constraints(3, 1, 600)) == []
    for s in plan["sessions"]:
        assert s["eligible"] and s["utility"]["total"] > 0
        assert s["explanation"]

    ex = api.get(f"/api/plans/{plan['id']}/explain", headers=h).json()
    assert ex["optimization"]["status"] == "OPTIMAL"
    assert ex["optimization"]["objective"] >= ex["optimization"]["greedy_baseline"]["objective"] - 1e-9
    for item in ex["higher_ranked_not_selected"]:
        assert item["reason"]

    cid = plan["sessions"][0]["candidate_id"]
    cx = api.get(f"/api/candidates/{cid}/explain", headers=h).json()
    assert cx["selected"] and cx["feature_schema_version"] == 2

    assert api.post(f"/api/plans/{plan['id']}/accept", headers=h).json()["status"] == "accepted"
    ics = api.get(f"/api/plans/{plan['id']}/export.ics", headers=h)
    assert ics.status_code == 200 and ics.headers["content-type"].startswith("text/calendar")
    assert ics.text.count("BEGIN:VEVENT") == 3


def test_candidates_generate_and_rank(api, user_headers):
    loc, goal = setup_user(api, user_headers)
    body = {"location_id": loc["id"], "goal_id": goal["id"], "limit": 20}
    gen = api.post("/api/candidates/generate", json=body, headers=user_headers).json()
    ranked = api.post("/api/candidates/rank", json=body, headers=user_headers).json()
    assert gen["total"] >= gen["eligible"] > 0
    scores = [c["score"] for c in ranked["candidates"]]
    assert scores == sorted(scores, reverse=True) and ranked["ranker"] == "utility-v1"


def test_hard_weather_limits_are_never_scheduled(api, user_headers, fixture_weather):
    zone = ZoneInfo(TZ)
    today = datetime.now(zone).date()

    def wet_tomorrow(dt, v):
        if dt.date() == today + timedelta(days=1):
            v["chance_of_rain"] = 95

    fixture_weather.forecast = make_forecast(today, 3, override=wet_tomorrow)
    loc, goal = setup_user(api, user_headers, {"duration_minutes": 30, "sessions_per_week": 7, "separate_days": False, "max_sessions_per_day": 3})
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=user_headers).json()
    assert all(s["start"][:10] != str(today + timedelta(days=1)) for s in plan["sessions"])
    assert all(s["eligible"] for s in plan["sessions"])


def test_locked_session_survives_refresh_and_superseded_plans_are_read_only(api, user_headers):
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    s0 = plan["sessions"][0]
    r = api.patch(f"/api/plans/{plan['id']}/sessions/{s0['id']}", json={"locked": True}, headers=h)
    assert r.status_code == 200 and r.json()["sessions"][0]["locked"]
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    new = api.post(f"/api/plans/{plan['id']}/refresh", headers=h).json()
    assert any(s["start"] == s0["start"] and s["locked"] for s in new["sessions"])
    api.post(f"/api/plans/{new['id']}/accept", headers=h)
    # version conflict: the old plan is superseded and cannot be edited
    assert api.delete(f"/api/sessions/{s0['id']}", headers=h).status_code == 409
    assert api.post(f"/api/plans/{plan['id']}/refresh", headers=h).status_code == 409


def test_unschedulable_goal_returns_partial_plan_with_reason(api, user_headers, monkeypatch):
    # 7 daily sessions can't fit in a 4-day horizon, whatever the time of day the test runs
    # (with 7 days, a run before noon could fit all seven 12:00–13:00 windows).
    from backend.config import get_settings

    monkeypatch.setattr(get_settings(), "planning_horizon_days", 4)
    loc, goal = setup_user(api, user_headers, {"duration_minutes": 30, "sessions_per_week": 7}, start="12:00", end="13:00")
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=user_headers).json()
    assert len(plan["sessions"]) < 7
    assert "Scheduled" in plan["notes"]


def test_provider_outage_falls_back_to_stale_snapshot(api, user_headers, fixture_weather):
    loc, goal = setup_user(api, user_headers)
    fixture_weather.fail = True
    r = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"], "refresh_weather": True}, headers=user_headers)
    assert r.status_code == 201
    assert "last saved forecast" in r.json()["notes"]


def test_provider_outage_without_cache_is_a_clean_502(api, user_headers, fixture_weather):
    fixture_weather.fail = True
    r = api.post("/api/locations", json={"query": "Nowhere"}, headers=user_headers)
    assert r.status_code == 502 and "FIXTURE" not in r.text and FAKE_KEY not in r.text


def test_credentials_never_reach_clients(api, user_headers):
    health = api.get("/api/health")
    assert FAKE_KEY not in health.text
    loc, _ = setup_user(api, user_headers)
    weather = api.get(f"/api/weather/{loc['id']}", headers=user_headers)
    assert weather.status_code == 200 and FAKE_KEY not in weather.text
    assert weather.json()["forecast"]["issued_at"]


def test_auth_and_ownership(api, user_headers):
    loc, goal = setup_user(api, user_headers)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=user_headers).json()
    assert api.get(f"/api/plans/{plan['id']}").status_code == 401
    assert api.get(f"/api/plans/{plan['id']}", headers={"X-User-Id": "someone-else"}).status_code == 404
    assert api.get(f"/api/plans/{plan['id']}/export.ics", headers={"X-User-Id": "someone-else"}).status_code == 404


def test_goal_patch_updates_buffers(api, user_headers):
    _, goal = setup_user(api, user_headers)
    r = api.patch(f"/api/goals/{goal['id']}", json={"prep_minutes": 15}, headers=user_headers).json()
    assert r["prep_minutes"] == 15 and r["duration_minutes"] == goal["duration_minutes"]


def test_ensure_schema_adds_missing_columns_to_an_old_database(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:  # the goals table as it existed before Phase 1
        conn.execute(sa.text(
            "CREATE TABLE goals (id INTEGER PRIMARY KEY, user_id INTEGER, activity VARCHAR(64), duration_minutes INTEGER,"
            " sessions_per_week INTEGER, separate_days BOOLEAN, min_gap_minutes INTEGER, active BOOLEAN, created_at DATETIME)"
        ))
        conn.execute(sa.text("INSERT INTO goals VALUES (1, 1, 'run', 30, 3, 1, 0, 1, NULL)"))
    ran = ensure_schema(engine)
    assert any("prep_minutes" in s for s in ran) and any("max_sessions_per_day" in s for s in ran)
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT prep_minutes, travel_minutes FROM goals")).one() == (0, 0)
    assert ensure_schema(engine) == []  # idempotent


def test_monitoring_endpoints(api, user_headers, monkeypatch):
    from backend.config import get_settings

    r = api.get("/api/models/active", headers=user_headers).json()
    assert r["ranking"]["active_for_you"] == "utility-v1" and r["completion_model"]["active"] is False
    assert api.get("/api/metrics").status_code == 403  # disabled without ADMIN_TOKEN
    monkeypatch.setattr(get_settings(), "admin_token", "t0ken-for-tests")
    assert api.get("/api/metrics", headers={"X-Admin-Token": "wrong"}).status_code == 401
    m = api.get("/api/metrics", headers={"X-Admin-Token": "t0ken-for-tests"})
    assert m.status_code == 200 and "optimizer" in m.json()
