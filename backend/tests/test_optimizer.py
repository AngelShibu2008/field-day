"""CP-SAT correctness, checked against exhaustive enumeration on small instances."""

import itertools
import math
import random

import pytest
from ortools.sat.python import cp_model

from backend.services import optimizer
from backend.services.optimizer import (
    Constraints,
    OptCandidate,
    OptimizerInputError,
    greedy,
    lexicographic_key,
    objective_value,
    solve,
    validate,
    validate_schedule,
)

H = 3600


def cand(key, day, hour, score, minutes=60, forced=False, before=0, after=0, eligible=True):
    start = day * 86400 + int(hour * H)
    end = start + minutes * 60
    return OptCandidate(key, start, end, f"d{day}", score, forced, start - before * 60, end + after * 60, eligible)


def feasible_subsets(cands, rules):
    for r in range(len(cands) + 1):
        for combo in itertools.combinations(cands, r):
            combo = sorted(combo, key=lambda c: c.start_epoch)
            if any(c.forced for c in cands if c not in combo):
                continue
            if any(not c.eligible and not c.forced for c in combo):
                continue
            if validate(list(combo), rules):
                continue
            yield list(combo)


def random_instance(rng):
    cands = [
        cand(i, rng.randint(0, 2), rng.randint(6, 18), round(rng.random(), 3), rng.choice([30, 60, 90]),
             before=rng.choice([0, 15, 30]), after=rng.choice([0, 15]))
        for i in range(rng.randint(3, 9))
    ]
    rules = Constraints(target=rng.randint(1, 4), max_per_day=rng.choice([None, 1, 2]), recovery_minutes=rng.choice([0, 60, 240]))
    return cands, rules


@pytest.mark.parametrize("seed", range(25))
def test_lexicographic_cp_sat_matches_exhaustive_search(seed):
    cands, rules = random_instance(random.Random(seed))
    result = solve(cands, rules, workers=1)
    assert result.status == "OPTIMAL" and result.lexicographic_optimal
    chosen = [c for c in cands if c.key in result.selected]
    assert validate(chosen, rules) == [] and result.violations == []
    best = max(lexicographic_key(s, rules.target) for s in feasible_subsets(cands, rules))
    assert lexicographic_key(chosen, rules.target)[0] == best[0]
    assert result.utility == pytest.approx(best[1], abs=1e-6)
    assert result.shortfall == max(rules.target - len(chosen), 0)
    g = greedy(cands, rules)
    assert lexicographic_key([c for c in cands if c.key in g.selected], rules.target) <= best


@pytest.mark.parametrize("seed", range(10))
def test_penalty_baseline_matches_exhaustive_search_for_its_own_objective(seed):
    cands, rules = random_instance(random.Random(100 + seed))
    result = solve(cands, rules, mode="penalty", workers=1)
    best = max(objective_value(s, rules.target) for s in feasible_subsets(cands, rules))
    chosen = [c for c in cands if c.key in result.selected]
    assert objective_value(chosen, rules.target) == pytest.approx(best, abs=1e-3)


def test_counterexample_penalty_prefers_fewer_sessions():
    """Found by seeded search (seed 1993), reduced by hand. 24 h recovery, target 3.

    The great window b (day 0, noon) ends too late for any day-1 run, so the only 3-session plan
    is a + c + e (utility 0.2). The legacy objective scores b + d at 2.0 − 1.001 = 0.999 > 0.2 and
    schedules only two runs; goal-first lexicographic optimization schedules three."""
    a = cand(0, 0, 8, 0.1, minutes=120)
    b = cand(1, 0, 12, 1.0, minutes=120)
    c = cand(2, 1, 10, 0.1, minutes=120)
    d = cand(3, 2, 9, 1.0)
    e = cand(4, 2, 13, 0.0)
    rules = Constraints(target=3, recovery_minutes=1440)
    pen = solve([a, b, c, d, e], rules, mode="penalty")
    lex = solve([a, b, c, d, e], rules)
    assert sorted(pen.selected) == [1, 3] and pen.shortfall == 1
    assert sorted(lex.selected) == [0, 2, 4] and lex.shortfall == 0 and lex.lexicographic_optimal


def test_optimizer_beats_greedy_on_a_known_trap():
    a = cand(0, 0, 9, 0.9, minutes=120)  # 9:00–11:00
    b = cand(1, 0, 8.5, 0.6, minutes=60)  # overlaps a
    c = cand(2, 0, 10, 0.6, minutes=60)  # overlaps a
    rules = Constraints(target=2)
    assert sorted(solve([a, b, c], rules).selected) == [1, 2]
    assert greedy([a, b, c], rules).selected == [0]


def test_locked_window_is_always_kept():
    good = cand(0, 0, 9, 0.95)
    locked = cand(1, 0, 9, 0.1, minutes=30, forced=True)
    assert solve([good, locked], Constraints(target=1)).selected == [1]


def test_conflicting_locks_are_reported_and_never_dropped():
    a = cand(0, 0, 9, 0.5, forced=True)
    b = cand(1, 0, 9, 0.5, forced=True)
    r = solve([a, b], Constraints(target=2))
    assert r.status == "LOCK_CONFLICT" and r.selected == [] and r.dropped_locked == []
    assert r.lock_conflicts[0]["code"] == "lock_overlap" and r.lock_conflicts[0]["keys"] == [0, 1]


def test_lock_repair_keeps_maximum_cardinality_subset():
    # earliest-start greedy would keep A (8–12) and lose B and C; the optimum keeps B and C.
    A = cand(0, 0, 8, 0.9, minutes=240, forced=True)
    B = cand(1, 0, 9, 0.2, minutes=60, forced=True)
    C = cand(2, 0, 11, 0.2, minutes=60, forced=True)
    rules = Constraints(target=2)
    assert solve([A, B, C], rules).status == "LOCK_CONFLICT"
    r = solve([A, B, C], rules, allow_lock_repair=True)
    assert r.status == "OPTIMAL" and sorted(r.selected) == [1, 2] and r.dropped_locked == [0]
    assert any("authorized" in x for x in r.reasons)


def test_locks_over_the_daily_limit_are_a_conflict_not_a_silent_increase():
    a, b = cand(0, 0, 8, 0.5, forced=True), cand(1, 0, 15, 0.5, forced=True)
    r = solve([a, b], Constraints(target=2, max_per_day=1))
    assert r.status == "LOCK_CONFLICT" and r.lock_conflicts[0]["code"] == "lock_daily_limit"
    assert validate_schedule([a, b], Constraints(2, 1))[0]["code"] == "daily_limit"


def test_unsafe_lock_is_kept_and_flagged():
    unsafe = cand(0, 0, 9, 0.5, forced=True, eligible=False)
    other = cand(1, 1, 9, 0.5)
    r = solve([unsafe, other], Constraints(target=2))
    assert r.selected == [0, 1]
    assert [v["code"] for v in r.violations] == ["locked_unsafe"] and r.violations[0]["severity"] == "needs_decision"
    # an unlocked ineligible window is never scheduled
    assert solve([cand(2, 0, 9, 1.0, eligible=False)], Constraints(1)).selected == []


def test_sub_minute_overlap_is_detected_by_solver_and_validator():
    a = OptCandidate(0, 0, 1830, "d0", 0.9)  # ends 30 s past the half hour
    b = OptCandidate(1, 1815, 3615, "d0", 0.9)  # starts 15 s before a ends
    r = solve([a, b], Constraints(target=2))
    assert len(r.selected) == 1  # minute rounding would have allowed both
    assert validate([a, b], Constraints(2))


@pytest.mark.parametrize("bad", [
    [OptCandidate(0, 0, 60, "d", 0.5), OptCandidate(0, 100, 160, "d", 0.5)],  # duplicate key
    [OptCandidate(0, 60, 60, "d", 0.5)],  # empty interval
    [OptCandidate(0, 0, 60, "d", float("nan"))],
    [OptCandidate(0, 0, 60, "d", 1.5)],
    [OptCandidate(0, 0, 60, "d", 0.5, busy_start=10)],  # busy doesn't cover the session
])
def test_invalid_inputs_are_rejected(bad):
    with pytest.raises(OptimizerInputError):
        solve(bad, Constraints(1))


def test_invalid_rules_are_rejected():
    with pytest.raises(OptimizerInputError):
        solve([cand(0, 0, 9, 0.5)], Constraints(target=-1))
    with pytest.raises(OptimizerInputError):
        solve([cand(0, 0, 9, 0.5)], Constraints(target=1, max_per_day=0))


def test_solver_failure_falls_back_to_locks_and_is_still_validated(monkeypatch):
    monkeypatch.setattr(cp_model.CpSolver, "solve", lambda self, model, *a, **k: cp_model.UNKNOWN)
    locked = cand(0, 0, 9, 0.5, forced=True)
    r = solve([locked, cand(1, 1, 9, 0.9)], Constraints(target=2))
    assert r.status == "FALLBACK" and r.selected == [0] and r.lexicographic_optimal is False
    assert r.violations == [] and r.shortfall == 1


def test_validator_reports_structured_errors():
    a, b = cand(0, 0, 9, 0.5), cand(1, 0, 9, 0.5)
    codes = {v["code"] for v in validate_schedule([a, b], Constraints(target=2))}
    assert "overlap" in codes
    rules = Constraints(target=1, horizon_start=a.start_epoch + 1)
    assert validate_schedule([a], rules)[0]["code"] == "horizon"
    busy = [(a.start_epoch + 600, a.start_epoch + 900)]
    assert validate_schedule([a], Constraints(1), calendar_busy=busy)[0]["code"] == "calendar_conflict"
    locked = cand(5, 2, 9, 0.5, forced=True)
    assert validate_schedule([a], Constraints(1), pool=[a, locked])[0]["code"] == "lock_missing"
    assert validate_schedule([cand(6, 0, 9, 0.5, eligible=False)], Constraints(1))[0]["code"] == "weather"


def test_infeasible_goal_returns_partial_schedule_with_slack():
    only = [cand(0, 0, 9, 0.8), cand(1, 0, 15, 0.7)]
    result = solve(only, Constraints(target=3, max_per_day=1))
    assert len(result.selected) == 1 and result.shortfall == 2 and result.lexicographic_optimal


def test_recovery_and_buffers_are_enforced():
    a, b = cand(0, 0, 9, 0.9), cand(1, 0, 11, 0.9)
    assert len(solve([a, b], Constraints(target=2, recovery_minutes=90)).selected) == 1
    c = cand(2, 0, 10, 0.9, before=0, after=30)
    d = cand(3, 0, 11, 0.9, before=20)
    assert len(solve([c, d], Constraints(target=2)).selected) == 1


def test_result_reports_solver_metadata():
    r = solve([cand(0, 0, 9, 0.5)], Constraints(target=1))
    assert r.status == "OPTIMAL" and r.runtime_ms >= 0 and r.best_bound == pytest.approx(r.objective)
    assert [s["stage"][0] for s in r.stages] == ["1", "2"] and r.gap == pytest.approx(0)


def test_stability_bonus_keeps_accepted_session_when_alternative_is_marginally_better():
    current, better = cand(0, 0, 9, 0.60), cand(1, 0, 9.5, 0.62)
    rules = Constraints(target=1)
    assert solve([current, better], rules).selected == [1]
    assert solve([current, better], rules, bonus={0: 0.1}).selected == [0]
    assert math.isclose(solve([current, better], rules, bonus={0: 0.1}).utility, 0.7)


# ── Multi-activity (joint) optimization ────────────────────────────────────

from backend.services.optimizer import GroupRule, multi  # noqa: E402


def gcand(key, group, day, hour, score, minutes=60, forced=False):
    c = cand(key, day, hour, score, minutes, forced)
    c.group = group
    return c


def multi_instance(rng):
    cands = [gcand(i, rng.choice(["run", "tennis", "hike"]), rng.randint(0, 2), rng.randint(6, 18),
                   round(rng.random(), 3), rng.choice([30, 60, 120])) for i in range(rng.randint(4, 10))]
    groups = {
        "run": GroupRule(rng.randint(0, 3), rng.choice([None, 1]), rng.choice([0, 600, 1440]), rng.choice([1, 9])),
        "tennis": GroupRule(rng.randint(0, 2), rng.choice([None, 1, 2]), rng.choice([0, 120]), 1),
        "hike": GroupRule(rng.randint(0, 1), 1, 0, rng.choice([1, 81])),
    }
    return cands, multi(groups)


@pytest.mark.parametrize("seed", range(30))
def test_multi_goal_cp_sat_matches_exhaustive_search(seed):
    cands, rules = multi_instance(random.Random(500 + seed))
    r = solve(cands, rules, workers=1)
    assert r.status == "OPTIMAL" and r.lexicographic_optimal and r.violations == []
    chosen = [c for c in cands if c.key in r.selected]
    best = max(lexicographic_key(s, rules) for s in feasible_subsets(cands, rules))
    assert lexicographic_key(chosen, rules)[0] == best[0]
    assert r.utility == pytest.approx(best[1], abs=1e-6)
    g = greedy(cands, rules)
    assert not [v for v in g.violations if v["severity"] == "error"]
    assert lexicographic_key([c for c in cands if c.key in g.selected], rules) <= best


def test_recovery_is_activity_specific_and_overlap_is_global():
    run1, run2 = gcand(0, "run", 0, 8, 0.9), gcand(1, "run", 0, 12, 0.9)
    tennis = gcand(2, "tennis", 0, 10, 0.9)
    clash = gcand(3, "tennis", 0, 8.5, 1.0)  # overlaps run1
    rules = multi({"run": GroupRule(2, recovery_minutes=600), "tennis": GroupRule(1)})
    r = solve([run1, run2, tennis, clash], rules)
    # runs need 10 h recovery between each other, so only one run; tennis isn't bound by running's recovery
    assert sum(1 for k in r.selected if k in (0, 1)) == 1
    assert sum(1 for k in r.selected if k in (2, 3)) == 1  # tennis still scheduled
    chosen = [c for c in [run1, run2, tennis, clash] if c.key in r.selected]
    assert not optimizer.validate(chosen, rules)
    assert not (0 in r.selected and 3 in r.selected)  # never double-booked


def test_priority_tiers_fill_the_important_goal_first():
    # one slot only: high-priority hike beats a higher-utility run
    hike = gcand(0, "hike", 0, 9, 0.1, minutes=120)
    run = gcand(1, "run", 0, 9.5, 1.0)
    rules = multi({"hike": GroupRule(1, weight=3), "run": GroupRule(1, weight=1)})
    assert solve([hike, run], rules).selected == [0]
    equal = multi({"hike": GroupRule(1, weight=1), "run": GroupRule(1, weight=1)})
    assert solve([hike, run], equal).selected == [1]


def test_multi_goal_cvar_matches_exhaustive_search():
    from backend.services import optimizer as O

    rng = random.Random(77)
    for _ in range(8):
        cands, rules = multi_instance(rng)
        M = 4
        feas = {c.key: [rng.randint(0, 1) for _ in range(M)] for c in cands}
        scen = O.ScenarioModel(feas, M, 0.75, 0.7)
        r = solve(cands, rules, risk=scen, workers=1)
        groups_of = {c.key: c.group for c in cands}

        def value(sub):
            L = O.scenario_losses([c.key for c in sub], scen, rules, groups_of)
            return round(sum(c.score for c in sub) - 0.7 * O.cvar_of(L, scen.probs(), 0.75)[1], 6)

        best = max((lexicographic_key(s, rules)[0], value(s)) for s in feasible_subsets(cands, rules))
        chosen = [c for c in cands if c.key in r.selected]
        assert (lexicographic_key(chosen, rules)[0], value(chosen)) == pytest.approx(best, abs=1e-5)
