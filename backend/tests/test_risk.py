"""Phase 3: ensemble scenarios, CVaR, alternatives, what-if, rolling-horizon replanning."""

import itertools
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backend.schemas import WeatherLimits
from backend.services import ensemble, optimizer, replan, risk
from backend.services.optimizer import Constraints, OptCandidate

from .fake_ensemble import FakeEnsemble
from .fixtures import TZ, make_forecast
from .test_api import setup_user


# ── CVaR on small known examples ───────────────────────────────────────────


def test_cvar_known_examples():
    assert risk.cvar([0] * 9 + [1], 0.9) == (0, pytest.approx(1.0))
    assert risk.cvar([0] * 8 + [1, 2], 0.8)[1] == pytest.approx(1.5)  # mean of the worst 20 %
    assert risk.cvar([0] * 8 + [1, 2], 0.9)[1] == pytest.approx(2.0)
    assert risk.cvar([3] * 5, 0.9)[1] == pytest.approx(3.0)
    assert risk.cvar([0, 1, 2, 3], 0.5)[1] == pytest.approx(2.5)


def exact_value(sel, rules, feas, M, alpha, lam):
    util = sum(c.score for c in sel)
    L = risk.losses([feas[c.key] for c in sel], rules.target, M)
    return util - lam * risk.cvar(L, alpha)[1]


@pytest.mark.parametrize("seed", range(15))
def test_cvar_cpsat_matches_brute_force(seed):
    """Goal-first: maximize sessions, then utility − λ·CVaR, against exhaustive enumeration."""
    rng = random.Random(seed)
    n, M, alpha = rng.randint(3, 7), 5, rng.choice([0.8, 0.9])
    lam = rng.choice([0.3, 1.0, 2.0])
    cands = []
    for k in range(n):
        start = rng.randint(0, 40) * 1800
        cands.append(OptCandidate(k, start, start + 1800, f"d{start // 86400}", round(rng.random(), 4)))
    feas = {k: [rng.randint(0, 1) for _ in range(M)] for k in range(n)}
    rules = Constraints(rng.randint(1, 3), rng.choice([None, 1]), rng.choice([0, 60]))
    res = optimizer.solve(cands, rules, risk=risk.ScenarioRisk(feas, M, alpha, lam))
    subsets = [list(sub) for r in range(0, n + 1) for sub in itertools.combinations(cands, r)
               if not optimizer.validate(list(sub), rules)]
    best = max((len(s), round(exact_value(s, rules, feas, M, alpha, lam), 6)) for s in subsets)
    chosen = [c for c in cands if c.key in res.selected]
    assert res.lexicographic_optimal and not optimizer.validate(chosen, rules)
    assert len(chosen) == best[0]
    assert exact_value(chosen, rules, feas, M, alpha, lam) == pytest.approx(best[1], abs=1e-5)
    assert res.objective == pytest.approx(best[1], abs=1e-5)
    assert res.risk["cvar"] == pytest.approx(risk.cvar(risk.losses([feas[c.key] for c in chosen], rules.target, M), alpha)[1])


def test_goal_first_vs_tradeoff_with_fragile_and_robust_options():
    """Either one robust window r, or two fragile windows x1 + x2 (each dry in 1 of 4 members).

    Goal-first takes x1 + x2 (two sessions beat one). The trade-off (λ = 1, w = 0.5/session)
    compares 1.0 − 0 − CVaR 2.0 = −1.0 with 0.9 − 0.5 − CVaR 1.0 = −0.6 and picks r."""
    r = OptCandidate(0, 0, 7200, "d0", 0.9)
    x1 = OptCandidate(1, 0, 3600, "d0", 0.5)
    x2 = OptCandidate(2, 3600, 7200, "d0", 0.5)
    feas = {0: [1, 1, 1, 1], 1: [1, 0, 0, 0], 2: [0, 1, 0, 0]}
    rules = Constraints(2)
    scen = risk.ScenarioRisk(feas, 4, 0.75, 1.0)
    goal = optimizer.solve([r, x1, x2], rules, risk=scen)
    trade = optimizer.solve([r, x1, x2], rules, risk=scen, mode="tradeoff", shortfall_weight=0.5)
    assert sorted(goal.selected) == [1, 2] and goal.risk["cvar"] == pytest.approx(2.0)
    assert trade.selected == [0] and trade.risk["cvar"] == pytest.approx(1.0)
    assert trade.objective == pytest.approx(0.9 - 0.5 - 1.0)


def test_risk_aversion_trades_utility_for_reliability():
    # window 0: best utility but wet in 4/5 members; window 1: slightly worse, always dry
    cands = [OptCandidate(0, 0, 1800, "d0", 0.9), OptCandidate(1, 4000, 5800, "d0", 0.8)]
    feas = {0: [0, 0, 0, 0, 1], 1: [1, 1, 1, 1, 1]}
    rules = Constraints(1, 1)
    assert optimizer.solve(cands, rules).selected == [0]
    assert optimizer.solve(cands, rules, risk=risk.ScenarioRisk(feas, 5, 0.8, 0.5)).selected == [1]


# ── Ensemble parsing ───────────────────────────────────────────────────────


def test_parse_keeps_member_trajectories_and_missing_values():
    payload = FakeEnsemble(members=3).payload()
    payload["hourly"]["precipitation_member02"][5] = None
    ens = ensemble.parse(payload, "fixture")
    assert ens.size == 3 and len(ens.members["precip_mm"][0]) == len(ens.times)
    assert ens.members["precip_mm"][2][5] is None
    t = ens.times[5]
    row = risk.window_feasibility(ens, t - 1800, t, WeatherLimits())
    assert row[2] is None and row[0] == 1  # missing is unknown, never "dry"
    assert ens.member_ids == ["control", "member01", "member02"]
    assert ens.missing()["precip_mm"] == [0, 0, 1]


def test_member_missing_from_one_variable_is_dropped_everywhere():
    payload = FakeEnsemble(members=4).payload()
    del payload["hourly"]["wind_speed_10m_member02"]
    ens = ensemble.parse(payload, "fixture")
    assert ens.member_ids == ["control", "member01", "member03"]
    assert all(len(rows) == 3 for rows in ens.members.values())
    assert ens.dropped_members == [{"member": "member02", "reason": "missing from wind_kph"}]
    for k in [k for k in payload["hourly"] if k.startswith("wind_speed_10m")]:
        del payload["hourly"][k]
    with pytest.raises(ensemble.EnsembleUnavailable):
        ensemble.parse(payload, "fixture")


def test_timestamps_must_be_increasing():
    payload = FakeEnsemble(members=2).payload()
    payload["hourly"]["time"][3] = payload["hourly"]["time"][2]
    with pytest.raises(ensemble.EnsembleUnavailable):
        ensemble.parse(payload, "fixture")


def test_scenario_evaluator_alignment_losses_and_exposure():
    from backend.schemas import PreferredConditions
    from backend.services import scenarios

    zone = ZoneInfo(TZ)
    day = datetime.now(zone).date() + timedelta(days=1)
    wet = lambda dt, m: dt.date() == day and dt.hour == 10 and m in (1, 3)  # noqa: E731
    ens = ensemble.parse(FakeEnsemble(members=4, wet=wet).payload(), "fixture")
    start = int(datetime(day.year, day.month, day.day, 9, 30, tzinfo=zone).timestamp())  # 9:30–10:00
    dry = start + 6 * 3600
    feats = {"in_preferred_time": 0, "daylight_margin_min": 60}
    mat = scenarios.evaluate(ens, [(1, start, start + 1800, feats), (2, dry, dry + 1800, feats)], WeatherLimits(), PreferredConditions())
    assert mat.member_ids == ens.member_ids and mat.probabilities == [0.25] * 4
    c = mat.candidates[1]
    assert c.feasible == [1, 0, 1, 0] and c.loss == [0, 1, 0, 1]
    assert c.realized[1] == 0 and c.realized[0] == c.utility[0] > 0
    # the 2 mm hour ending at 10:00 overlaps the 30-min window by half
    assert c.precip_mm[1] == pytest.approx(1.0)
    assert c.summary["feasibility_fraction"] == 0.5 and "not a calibrated" in c.summary["note"]
    assert mat.candidates[2].feasible == [1, 1, 1, 1]
    assert set(mat.feasible_matrix()) == {1, 2} and all(len(r) == 4 for r in mat.feasible_matrix().values())


# ── API ────────────────────────────────────────────────────────────────────


def tomorrow_afternoon_wet(share: int):
    zone = ZoneInfo(TZ)
    tomorrow = datetime.now(zone).date() + timedelta(days=1)
    return lambda dt, m: dt.date() == tomorrow and 12 <= dt.hour <= 17 and m < share


def test_plan_without_ensemble_reports_risk_unavailable(api, user_headers):
    loc, goal = setup_user(api, user_headers)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=user_headers).json()
    assert plan["risk_available"] is False
    r = api.get(f"/api/plans/{plan['id']}/risk", headers=user_headers).json()
    assert r["available"] is False and "reason" in r
    ex = api.get(f"/api/plans/{plan['id']}/explain", headers=user_headers).json()
    assert ex["optimization"]["solver"] == "cp-sat-lex" and "unavailable" in ex["optimization"]["details"]["risk_model"]


def test_risk_aware_plan_avoids_windows_wet_in_most_members(api, user_headers):
    fake = FakeEnsemble(members=10, wet=tomorrow_afternoon_wet(8)).install()
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 3})
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    assert plan["risk_available"] and fake.calls == 1
    tomorrow = str(datetime.now(ZoneInfo(TZ)).date() + timedelta(days=1))
    for s in plan["sessions"]:
        if s["start"][:10] == tomorrow:
            assert int(s["start"][11:13]) < 11 or s["risk"]["p_feasible"] > 0.5
    r = api.get(f"/api/plans/{plan['id']}/risk", headers=h).json()
    assert r["available"] and r["members"] == 10 and 0 <= r["p_goal_met"] <= 1
    assert all(x["p_feasible"] is not None for x in r["sessions"])
    assert sum(d["probability"] for d in r["sessions_ok_distribution"]) == pytest.approx(1.0)
    ex = api.get(f"/api/plans/{plan['id']}/explain", headers=h).json()
    assert ex["optimization"]["solver"] == "cp-sat-lex-cvar"
    # cached: a second plan within the TTL does not call the provider again
    api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h)
    assert fake.calls == 1


def test_alternatives_and_what_if(api, user_headers):
    FakeEnsemble(members=10, wet=tomorrow_afternoon_wet(6)).install()
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    alts = api.get(f"/api/plans/{plan['id']}/alternatives", headers=h).json()
    by = {a["profile"]: a for a in alts["alternatives"]}
    assert set(by) == set(risk.PROFILES)
    assert all(a["feasible"] and a["scheduled"] == 3 for a in by.values())
    assert by["reliability_first"]["risk"]["p_goal_met"] >= by["convenience_first"]["risk"]["p_goal_met"]
    assert by["stability_first"]["changes"] == 0

    full = api.get(f"/api/plans/{plan['id']}", params={"include_candidates": True}, headers=h).json()
    chosen = {s["candidate_id"] for s in plan["sessions"]}
    other = next(c for c in full["candidates"] if c["eligible"] and c["id"] not in chosen)
    w = api.get(f"/api/plans/{plan['id']}/what-if", params={"candidate_id": other["id"]}, headers=h).json()
    assert w["feasible"] and other["id"] in {s["candidate_id"] for s in w["with_this_time"]["sessions"]}
    assert w["objective_difference"] <= 1e-6  # forcing a window can't beat the optimum
    bad = next((c for c in full["candidates"] if not c["eligible"]), None)
    if bad:
        wb = api.get(f"/api/plans/{plan['id']}/what-if", params={"candidate_id": bad["id"]}, headers=h).json()
        assert wb["feasible"] is False and "never relaxed" in wb["reason"]

    adopted = api.post(f"/api/plans/{plan['id']}/alternatives/reliability_first", headers=h)
    assert adopted.status_code == 201 and adopted.json()["status"] == "proposed" and adopted.json()["profile"] == "reliability_first"


def test_replan_thresholds_safety_idempotency_and_versions(api, user_headers, fixture_weather):
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)

    same = api.post(f"/api/plans/{plan['id']}/replan", json={"expected_version": plan["version"]}, headers=h).json()
    assert same["decision"] == "not_worth_it" and same["proposed_plan_id"] is None
    assert api.get(f"/api/plans/{plan['id']}", headers=h).json()["status"] == "accepted"  # untouched

    assert api.post(f"/api/plans/{plan['id']}/replan", json={"expected_version": plan["version"] + 5}, headers=h).status_code == 409

    # the forecast turns rainy over the first run: a safety violation forces a proposal
    first = plan["sessions"][0]
    s0 = datetime.fromisoformat(first["start"])
    zone = ZoneInfo(TZ)

    def rain_on_first(dt, v):
        if abs((dt - s0.astimezone(zone)).total_seconds()) <= 3600:
            v["chance_of_rain"] = 95

    fixture_weather.forecast = make_forecast(datetime.now(zone).date(), 3, override=rain_on_first)
    r = api.post(f"/api/plans/{plan['id']}/replan", json={"idempotency_key": "k1", "trigger": "forecast"}, headers=h).json()
    assert r["decision"] == "proposed" and r["safety_violations"]
    assert r["plan"]["status"] == "proposed"
    assert all(s["start"] != first["start"] for s in r["plan"]["sessions"])
    again = api.post(f"/api/plans/{plan['id']}/replan", json={"idempotency_key": "k1"}, headers=h).json()
    assert again["replayed"] and again["event_id"] == r["event_id"]
    hist = api.get(f"/api/plans/{plan['id']}/replanning", headers=h).json()
    assert [e["decision"] for e in hist][:2] == ["proposed", "not_worth_it"]


def test_monitor_interval_depends_on_proximity():
    now = 1_000_000
    assert replan.monitor_interval_seconds(now + 2 * 3600, now) == 900
    assert replan.monitor_interval_seconds(now + 10 * 3600, now) == 3600
    assert replan.monitor_interval_seconds(now + 72 * 3600, now) >= 3600
    assert replan.monitor_interval_seconds(None, now) >= 900


def test_stability_bonus_is_larger_for_near_sessions():
    assert risk.stability_bonus(1, 0.3) > risk.stability_bonus(48, 0.3) > 0


def test_solver_comparison_endpoint(api, user_headers):
    FakeEnsemble(members=10, wet=tomorrow_afternoon_wet(7)).install()
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    out = api.get(f"/api/plans/{plan['id']}/solvers", headers=h).json()
    rows = {r["solver"]: r for r in out["solvers"]}
    assert list(rows) == ["greedy", "deterministic", "lexicographic", "stochastic", "cvar", "stability"]
    assert all(r["available"] and r["violations"] == 0 for r in rows.values())
    assert rows["lexicographic"]["scheduled"] >= max(rows["deterministic"]["scheduled"], rows["greedy"]["scheduled"])
    lam = 0.5
    lex, cv = rows["lexicographic"], rows["cvar"]
    assert cv["scheduled"] == lex["scheduled"]
    assert cv["utility"] - lam * cv["cvar"] >= lex["utility"] - lam * lex["cvar"] - 1e-6
    assert rows["stochastic"]["expected_utility"] >= lex["expected_utility"] - 1e-6
    assert out["scenarios"]["member_ids"][0] == "control" and out["scenarios"]["issued_at"] == 1795521600


def test_replan_reports_original_vs_proposed_and_keeps_unsafe_locks(api, user_headers, fixture_weather):
    FakeEnsemble(members=6).install()
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    locked = plan["sessions"][0]
    api.patch(f"/api/sessions/{locked['id']}", json={"locked": True}, headers=h)
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)
    zone = ZoneInfo(TZ)
    s0 = datetime.fromisoformat(locked["start"]).astimezone(zone)

    def rain(dt, v):
        if abs((dt - s0).total_seconds()) <= 3600:
            v["chance_of_rain"] = 95

    fixture_weather.forecast = make_forecast(datetime.now(zone).date(), 3, override=rain)
    r = api.post(f"/api/plans/{plan['id']}/replan", json={}, headers=h).json()
    assert r["conflicts"] and r["conflicts"][0]["session_id"] == locked["id"]  # flagged, needs a decision
    comp = r["comparison"]
    for k in ("objective_difference", "expected_utility_difference", "cvar_difference", "weather_risk_difference", "modified_sessions"):
        assert k in comp
    assert comp["original"]["cvar"] is not None
    if r["proposed_plan_id"]:
        assert locked["start"] in {s["start"] for s in r["plan"]["sessions"]}  # locks are never moved automatically


def test_lock_conflict_api_returns_structured_409(api, user_headers):
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 3, "separate_days": False, "max_sessions_per_day": 3})
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    full = api.get(f"/api/plans/{plan['id']}", params={"include_candidates": True}, headers=h).json()
    taken = {s["candidate_id"] for s in plan["sessions"]}
    starts = [datetime.fromisoformat(s["start"]) for s in plan["sessions"]]
    days = {s["start"][:10] for s in plan["sessions"]}
    extra = next(c for c in full["candidates"] if c["eligible"] and c["id"] not in taken and c["start"][:10] in days
                 and all(abs((datetime.fromisoformat(c["start"]) - t).total_seconds()) >= 2 * 3600 for t in starts))
    assert api.post(f"/api/plans/{plan['id']}/sessions", json={"candidate_id": extra["id"]}, headers=h).status_code == 201
    for s in api.get(f"/api/plans/{plan['id']}", headers=h).json()["sessions"]:
        api.patch(f"/api/sessions/{s['id']}", json={"locked": True}, headers=h)
    api.patch(f"/api/goals/{goal['id']}", json={"max_sessions_per_day": 1, "separate_days": True}, headers=h)
    r = api.post(f"/api/plans/{plan['id']}/refresh", headers=h)
    assert r.status_code == 409 and r.json()["code"] == "lock_conflict"
    assert r.json()["conflicts"][0]["code"] == "lock_daily_limit" and r.json()["conflicts"][0]["windows"]
    repaired = api.post(f"/api/plans/{plan['id']}/refresh", params={"repair_locks": True}, headers=h)
    assert repaired.status_code == 201
