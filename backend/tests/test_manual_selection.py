"""Manual date/time selection: 7-day options, preference overrides, mandatory safety limits.

Weather is SYNTHETIC (FixtureWeather). The WeatherAPI fixture covers 3 days; days 4–7 are
tentative, which also checks that every day of the horizon is offered.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from backend.config import get_settings

from .fixtures import TZ, make_forecast
from .test_api import setup_user

ZONE = ZoneInfo(TZ)


def today():
    return datetime.now(ZONE).date()


def rainy_day_one(dt, v):
    if dt.date() == today() + timedelta(days=1):
        v.update(chance_of_rain=90, precip_mm=3.0, condition={"text": "Moderate rain", "icon": "//cdn.example/rain.png"})


def stormy_day_two(dt, v):
    if dt.date() == today() + timedelta(days=2) and 9 <= dt.hour < 13:
        v.update(condition={"text": "Patchy light rain with thunder", "icon": "//cdn.example/t.png"})


def plan_with(api, h, fixture_weather, override=None, goal=None):
    fixture_weather.forecast = make_forecast(today(), 3, override=override)
    loc, g = setup_user(api, h, goal or {"duration_minutes": 30, "sessions_per_week": 2})
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": g["id"]}, headers=h).json()
    return plan


def slots(options):
    return [s for d in options["days"] for s in d["slots"]]


def test_options_cover_every_day_and_classify_windows(api, user_headers, fixture_weather):
    h = user_headers
    plan = plan_with(api, h, fixture_weather, rainy_day_one)
    opts = api.get(f"/api/plans/{plan['id']}/options", headers=h).json()
    days = [d["date"] for d in opts["days"]]
    assert days == [(today() + timedelta(days=i)).isoformat() for i in range(get_settings().planning_horizon_days)]
    rainy = (today() + timedelta(days=1)).isoformat()
    rainy_slots = next(d for d in opts["days"] if d["date"] == rainy)["slots"]
    assert rainy_slots and all(s["status"] in ("warning", "blocked", "taken") for s in rainy_slots)
    warn = next(s for s in rainy_slots if s["status"] == "warning")
    assert warn["selectable"] and warn["needs_override"] and any("rain chance" in w for w in warn["warnings"])
    assert warn["suitability"] is not None  # low-scored windows still show their score
    # in-limit days have Recommended windows; every slot has weather and a status
    assert any(d["recommended_ids"] for d in opts["days"])
    assert all({"status", "weather", "suitability", "blocked_reasons"} <= set(s) for s in slots(opts))
    # windows already in the plan are "taken", windows overlapping them are blocked
    taken = [s for s in slots(opts) if s["status"] == "taken"]
    assert len(taken) == len(plan["sessions"])
    clash = [s for s in slots(opts) if s["status"] == "blocked" and "too close" in s["blocked_reasons"][0]]
    assert clash
    assert all(not s["selectable"] for s in taken + clash)


def test_override_needs_explicit_consent_and_is_kept(api, user_headers, fixture_weather):
    h = user_headers
    plan = plan_with(api, h, fixture_weather, rainy_day_one)
    session = plan["sessions"][0]
    opts = api.get(f"/api/plans/{plan['id']}/options", params={"session_id": session["id"]}, headers=h).json()
    assert any(s["status"] == "current" for s in slots(opts))
    warn = next(s for s in slots(opts) if s["status"] == "warning")
    r = api.patch(f"/api/sessions/{session['id']}", json={"candidate_id": warn["id"]}, headers=h)
    assert r.status_code == 409 and "anyway" in r.json()["detail"]
    r = api.patch(f"/api/sessions/{session['id']}", json={"candidate_id": warn["id"], "override": True}, headers=h)
    assert r.status_code == 200, r.text
    moved = next(s for s in r.json()["sessions"] if s["id"] == session["id"])
    assert moved["candidate_id"] == warn["id"] and moved["locked"] and moved["overridden"]
    assert "outside your weather limits" in moved["explanation"]


def test_safety_limits_are_mandatory(api, user_headers, fixture_weather):
    h = user_headers
    plan = plan_with(api, h, fixture_weather, stormy_day_two)
    storm_day = (today() + timedelta(days=2)).isoformat()
    full = api.get(f"/api/plans/{plan['id']}", params={"include_candidates": True}, headers=h).json()
    storm = [c for c in full["candidates"] if c["start"][:10] == storm_day and c["safety"]]
    assert storm and not any(c["eligible"] for c in storm)
    assert not any(s["candidate_id"] in {c["id"] for c in storm} for s in plan["sessions"])  # optimizer avoids them
    opts = api.get(f"/api/plans/{plan['id']}/options", params={"session_id": plan["sessions"][0]["id"]}, headers=h).json()
    shown = {s["id"]: s for s in slots(opts)}
    target = storm[0]["id"]
    assert shown[target]["status"] == "blocked" and "thunderstorm" in shown[target]["blocked_reasons"][0]
    r = api.patch(f"/api/sessions/{plan['sessions'][0]['id']}", json={"candidate_id": target, "override": True}, headers=h)
    assert r.status_code == 409 and "isn't safe" in r.json()["detail"]
    r = api.post(f"/api/plans/{plan['id']}/sessions", json={"candidate_id": target, "override": True}, headers=h)
    assert r.status_code == 409


def test_best_time_today_prefers_in_limit_then_higher_suitability(api, user_headers, fixture_weather):
    h = user_headers
    plan = plan_with(api, h, fixture_weather)
    opts = api.get(f"/api/plans/{plan['id']}/options", headers=h).json()
    order = {"recommended": 0, "ok": 1, "warning": 2}
    for day in opts["days"]:
        choosable = [s for s in day["slots"] if s["selectable"]]
        if not choosable:
            assert day["best_candidate_id"] is None and day["note"]
            continue
        best = next(s for s in choosable if s["id"] == day["best_candidate_id"])
        assert all((order[best["status"]], -(best["suitability"] or 0)) <= (order[s["status"]], -(s["suitability"] or 0))
                   for s in choosable)


def test_replan_keeps_a_manual_override_and_fills_the_rest(api, user_headers, fixture_weather):
    h = user_headers
    plan = plan_with(api, h, fixture_weather, rainy_day_one, {"duration_minutes": 30, "sessions_per_week": 3})
    first = plan["sessions"][0]
    opts = api.get(f"/api/plans/{plan['id']}/options", params={"session_id": first["id"]}, headers=h).json()
    warn = next(s for s in slots(opts) if s["status"] == "warning")
    api.patch(f"/api/sessions/{first['id']}", json={"candidate_id": warn["id"], "override": True}, headers=h)
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    new = api.post(f"/api/plans/{plan['id']}/refresh", headers=h).json()
    kept = [s for s in new["sessions"] if (s["start"], s["end"]) == (warn["start"], warn["end"])]
    assert len(kept) == 1 and kept[0]["locked"] and kept[0]["overridden"]  # not silently moved
    assert len(new["sessions"]) == 3  # the rest of the week is optimized around it


def test_replan_releases_a_pick_that_became_unsafe(api, user_headers, fixture_weather):
    h = user_headers
    plan = plan_with(api, h, fixture_weather)
    s0 = plan["sessions"][0]
    api.patch(f"/api/sessions/{s0['id']}", json={"locked": True}, headers=h)
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    start = datetime.fromisoformat(s0["start"])

    def storm(dt, v):
        if abs((dt - start).total_seconds()) < 2 * 3600:
            v.update(condition={"text": "Thundery outbreaks possible", "icon": "//cdn.example/t.png"})

    fixture_weather.forecast = make_forecast(today(), 3, override=storm)
    new = api.post(f"/api/plans/{plan['id']}/refresh", headers=h).json()
    assert all(s["start"] != s0["start"] for s in new["sessions"])
    assert "no longer safe" in new["notes"]


def test_override_flag_does_not_affect_in_limit_moves(api, user_headers, fixture_weather):
    h = user_headers
    plan = plan_with(api, h, fixture_weather)
    s0 = plan["sessions"][0]
    opts = api.get(f"/api/plans/{plan['id']}/options", params={"session_id": s0["id"]}, headers=h).json()
    ok = next(s for s in slots(opts) if s["status"] in ("recommended", "ok") and not s["provisional"])
    r = api.patch(f"/api/sessions/{s0['id']}", json={"candidate_id": ok["id"]}, headers=h).json()
    assert next(s for s in r["sessions"] if s["id"] == s0["id"])["overridden"] == []
