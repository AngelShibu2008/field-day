"""Multi-activity goals: joint optimization through the API."""

from datetime import datetime

from backend.services.optimizer import Constraints, GroupRule, OptCandidate, multi, validate

from .fake_ensemble import FakeEnsemble
from .test_api import setup_user


def add_goal(api, h, **body):
    r = api.post("/api/goals", json=body, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def test_activities_catalog_and_custom_names(api, user_headers):
    cat = {a["key"]: a for a in api.get("/api/activities", headers=user_headers).json()}
    assert {"run", "walk", "cycle", "hike", "tennis", "workout", "photography"} <= set(cat)
    setup_user(api, user_headers)
    g = add_goal(api, user_headers, activity="  Kayaking ", duration_minutes=90, sessions_per_week=1)
    assert g["activity"] == "kayaking" and g["activity_label"] == "Kayaking"
    assert add_goal(api, user_headers, activity="Jogging", duration_minutes=30, sessions_per_week=1)["activity"] == "run"


def test_joint_plan_schedules_every_goal_without_overlap(api, user_headers):
    h = user_headers
    loc, run = setup_user(api, h, {"activity": "run", "duration_minutes": 45, "sessions_per_week": 3, "min_gap_minutes": 600})
    tennis = add_goal(api, h, activity="tennis", duration_minutes=60, sessions_per_week=2, min_gap_minutes=1440, priority=3)
    photo = add_goal(api, h, activity="photography", label="Sunset photos", duration_minutes=30, sessions_per_week=2,
                     separate_days=False, priority=1)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": run["id"],
                                        "goal_ids": [tennis["id"], photo["id"]]}, headers=h).json()
    assert {g["id"] for g in plan["goals"]} == {run["id"], tennis["id"], photo["id"]}
    by_goal = {}
    for s in plan["sessions"]:
        by_goal.setdefault(s["goal_id"], []).append(s)
        assert s["activity_label"] in ("Running", "Tennis", "Sunset photos")
    assert len(by_goal[run["id"]]) == 3 and len(by_goal[tennis["id"]]) == 2 and len(by_goal[photo["id"]]) == 2
    # independent re-check: no overlap across activities, recovery per activity
    groups = {run["id"]: GroupRule(3, 1, 600), tennis["id"]: GroupRule(2, 1, 1440), photo["id"]: GroupRule(2, None, 0)}
    opt = []
    for s in plan["sessions"]:
        a, b = int(datetime.fromisoformat(s["start"]).timestamp()), int(datetime.fromisoformat(s["end"]).timestamp())
        opt.append(OptCandidate(s["id"], a, b, s["start"][:10], 0.5, group=s["goal_id"]))
    assert validate(opt, multi(groups)) == []
    # alternatives stay within the same activity
    for s in plan["sessions"]:
        assert all(a["goal_id"] == s["goal_id"] for a in s["alternatives"])
    ex = api.get(f"/api/plans/{plan['id']}/explain", headers=h).json()
    goals = {g["goal_id"]: g for g in ex["optimization"]["details"]["goals"]}
    assert goals[tennis["id"]]["priority"] == 3 and goals[run["id"]]["scheduled"] == 3
    assert ex["optimization"]["details"]["lexicographic_optimal"] is True


def test_moves_stay_within_activity_and_accept_supersedes_shared_goals(api, user_headers):
    h = user_headers
    loc, run = setup_user(api, h)
    walk = add_goal(api, h, activity="walk", duration_minutes=30, sessions_per_week=2, separate_days=False)
    single = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": walk["id"]}, headers=h).json()
    joint = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": run["id"], "goal_ids": [walk["id"]]}, headers=h).json()
    full = api.get(f"/api/plans/{joint['id']}", params={"include_candidates": True}, headers=h).json()
    run_session = next(s for s in joint["sessions"] if s["goal_id"] == run["id"])
    walk_window = next(c for c in full["candidates"] if c["goal_id"] == walk["id"] and c["eligible"]
                       and c["id"] not in {s["candidate_id"] for s in joint["sessions"]})
    r = api.patch(f"/api/sessions/{run_session['id']}", json={"candidate_id": walk_window["id"]}, headers=h)
    assert r.status_code == 409 and "different activity" in r.json()["detail"]
    api.post(f"/api/plans/{joint['id']}/accept", headers=h)
    assert api.get(f"/api/plans/{single['id']}", headers=h).json()["status"] == "superseded"


def test_joint_risk_reports_per_goal_and_replan_keeps_goals(api, user_headers, fixture_weather):
    FakeEnsemble(members=8).install()
    h = user_headers
    loc, run = setup_user(api, h)
    cycle = add_goal(api, h, activity="cycle", duration_minutes=60, sessions_per_week=2)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": run["id"], "goal_ids": [cycle["id"]]}, headers=h).json()
    r = api.get(f"/api/plans/{plan['id']}/risk", headers=h).json()
    assert r["available"] and r["target"] == 5 and len(r["per_goal"]) == 2
    for pg in r["per_goal"]:
        assert {"expected_feasible_sessions", "expected_shortfall", "cvar", "worst_case_loss", "goal_met_frequency"} <= set(pg)
    assert "not validated" in r["calibration"] and "worst_case_loss" in r
    alts = api.get(f"/api/plans/{plan['id']}/alternatives", headers=h).json()
    assert all(a["scheduled"] == 5 for a in alts["alternatives"])
    solvers = api.get(f"/api/plans/{plan['id']}/solvers", headers=h).json()["solvers"]
    assert all(s["violations"] == 0 for s in solvers if s["available"])
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    rp = api.post(f"/api/plans/{plan['id']}/replan", json={}, headers=h).json()
    assert rp["decision"] in ("proposed", "not_worth_it")
    if rp["proposed_plan_id"]:
        assert {g["id"] for g in rp["plan"]["goals"]} == {run["id"], cycle["id"]}
    ics = api.get(f"/api/plans/{plan['id']}/export.ics", headers=h).text
    assert "Running (" in ics and "Cycling (" in ics


def test_goal_location_and_weather_overrides_are_validated(api, user_headers):
    h = user_headers
    loc, _ = setup_user(api, h)
    assert api.post("/api/goals", json={"activity": "hike", "duration_minutes": 120, "sessions_per_week": 1,
                                        "location_id": 999999}, headers=h).status_code == 404
    g = add_goal(api, h, activity="hike", duration_minutes=120, sessions_per_week=1, location_id=loc["id"],
                 limits_override={"max_wind_kph": 15}, preferred_override={"wind_weight": 3})
    assert g["limits_override"] == {"max_wind_kph": 15} and g["location_id"] == loc["id"]
    assert api.post("/api/goals", json={"activity": "hike", "duration_minutes": 120, "sessions_per_week": 1,
                                        "limits_override": {"max_wind_kph": -5}}, headers=h).status_code == 422


def test_per_activity_weather_limits_apply(api, user_headers):
    h = user_headers
    loc, run = setup_user(api, h)
    tennis = add_goal(api, h, activity="tennis", duration_minutes=60, sessions_per_week=2, limits_override={"max_wind_kph": 5})
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": run["id"], "goal_ids": [tennis["id"]]}, headers=h).json()
    full = api.get(f"/api/plans/{plan['id']}", params={"include_candidates": True}, headers=h).json()
    tennis_windows = [c for c in full["candidates"] if c["goal_id"] == tennis["id"] and not c["tentative"]]
    run_windows = [c for c in full["candidates"] if c["goal_id"] == run["id"] and not c["tentative"]]
    assert tennis_windows and not any(c["eligible"] for c in tennis_windows)  # fixture wind 8 km/h > 5
    assert any(c["eligible"] for c in run_windows)
    assert any("Tennis" in (plan["notes"] or "") for _ in [0])
