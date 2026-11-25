"""Plan-level risk, alternative schedules by objective profile, and forced-candidate what-ifs.

All three re-solve over the plan's *stored* candidates and feature snapshots (no new forecast),
so they describe the plan as generated. Locked sessions stay forced in every variant.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Candidate, Plan
from . import activities, ensemble, explain, optimizer, risk
from .planner import goals_of
from .planner import goal_for, group_of, load_preferences, plan_rules


def _feasibility(db: Session, plan: Plan, cands: list[Candidate]) -> tuple[Any, dict[int, list[int | None]]]:
    """Per-member feasibility from the snapshot stored with each candidate at plan time (same
    member order for every goal/location); older plans fall back to re-evaluating the stored
    ensemble for the plan's location."""
    ens = ensemble.by_id(db, plan.ensemble_snapshot_id)
    if cands and all("scenario_q" in (c.display or {}) for c in cands):
        return ens, {c.id: c.display["scenario_q"] for c in cands}
    if ens is None:
        return None, {}
    user = plan.location  # preferences are per user + location
    limits, _ = load_preferences(db, type("U", (), {"id": plan.user_id})(), user)
    return ens, {c.id: risk.window_feasibility(ens, c.start_epoch, c.end_epoch, limits) for c in cands}


def plan_risk(db: Session, plan: Plan) -> dict[str, Any]:
    tz = ZoneInfo(plan.location.timezone)
    sessions = sorted(plan.sessions, key=lambda s: s.candidate.start_epoch)
    ens, feas = _feasibility(db, plan, [s.candidate for s in sessions])
    s = get_settings()
    stats = {sess.candidate.id: risk.window_stats(ens, sess.candidate.start_epoch, sess.candidate.end_epoch) for sess in sessions} if ens else {}
    rules = plan_rules(plan)
    out = risk.report(feas, [x.candidate.id for x in sessions], rules, ens, s.cvar_alpha, stats,
                      groups_of={x.candidate.id: group_of(plan, x.candidate) for x in sessions})
    when = {x.candidate.id: (x.id, explain.when(x.candidate.display), datetime.fromtimestamp(x.candidate.start_epoch, tz).isoformat(),
                             bool(x.candidate.display.get("provisional"))) for x in sessions}
    for row in out.get("sessions", []):
        sid, label, start, tentative = when[row["candidate_id"]]
        row.update({"session_id": sid, "when": label, "start": start, "tentative": tentative})
        c = next(x.candidate for x in sessions if x.candidate.id == row["candidate_id"])
        g = goal_for(plan, c)
        row.update({"goal_id": g.id, "activity": g.activity, "activity_label": g.label or activities.label(g.activity)})
    for pg in out.get("per_goal") or []:
        g = next((x for x in goals_of(plan) if x.id == pg["goal_id"]), None)
        if g is not None:
            pg.update({"activity": g.activity, "activity_label": g.label or activities.label(g.activity)})
    out["plan_id"] = plan.id
    out["target"] = rules.total_target
    out["scheduled"] = len(sessions)
    out["deterministic_shortfall"] = optimizer.evaluate([x.candidate.id for x in sessions],
                                                        [_one(plan, x.candidate) for x in sessions], rules)["shortfall"]
    return out


def _opt(plan: Plan, cands: list[Candidate], profile: str, feas: dict[int, list[int | None]], forced: set[int]) -> list[optimizer.OptCandidate]:
    s = get_settings()
    out = []
    for c in cands:
        row = feas.get(c.id)
        known = [v for v in row or [] if v is not None]
        p_ok = sum(known) / len(known) if known else None
        score = risk.profile_score(profile, c.score or 0.0, c.display.get("utility"), float(c.features.get("days_ahead", 0)),
                                   s.planning_horizon_days, p_ok)
        d = c.display
        out.append(optimizer.OptCandidate(c.id, c.start_epoch, c.end_epoch, d["local_date"], min(max(score, 0.0), 1.0),
                                          c.id in forced, d.get("busy_start_epoch"), d.get("busy_end_epoch"),
                                          bool(c.eligible) or c.id in forced, group_of(plan, c)))
    return out


def _one(plan: Plan, c: Candidate) -> optimizer.OptCandidate:
    d = c.display
    return optimizer.OptCandidate(c.id, c.start_epoch, c.end_epoch, d["local_date"], min(max(c.score or 0.0, 0.0), 1.0),
                                  False, d.get("busy_start_epoch"), d.get("busy_end_epoch"), True, group_of(plan, c))


def _solve(db: Session, plan: Plan, profile: str, forced_extra: set[int] | None = None, keep_current: bool = True) -> dict[str, Any]:
    s = get_settings()
    now = datetime.now(timezone.utc).timestamp()
    current = {x.candidate_id for x in plan.sessions}
    locked = {x.candidate_id for x in plan.sessions if x.locked or x.candidate.start_epoch <= now}
    forced = locked | (forced_extra or set())
    pool = [c for c in plan.candidates if (c.eligible and c.start_epoch > now) or c.id in forced]
    ens, feas = _feasibility(db, plan, pool)
    lam, beta = risk.profile_params(profile)
    rules = plan_rules(plan)
    opt = _opt(plan, pool, profile, feas, forced)
    bonus = {}
    if keep_current:
        for c in pool:
            if c.id in current and c.start_epoch > now:
                bonus[c.id] = risk.stability_bonus((c.start_epoch - now) / 3600, beta)
    scen = None
    M = len(next(iter(feas.values()))) if feas else 0
    if M and lam > 0:
        scen = risk.ScenarioRisk({k: [1 if v == 1 else 0 for v in row] for k, row in feas.items()}, M, s.cvar_alpha, lam)
    result = optimizer.solve(opt, rules, s.optimizer_time_limit_seconds, risk=scen, bonus=bonus)
    if result.status == "LOCK_CONFLICT":
        return {"status": result.status, "feasible": False, "sessions": [], "scheduled": 0, "shortfall": rules.total_target,
                "total_utility": 0.0, "changes": 0, "risk": {"available": False}, "reasons": result.reasons,
                "lock_conflicts": result.lock_conflicts, "objective": None, "solver": result.solver, "runtime_ms": round(result.runtime_ms, 1),
                "risk_aversion": lam, "stability_weight": beta}
    by_id = {c.id: c for c in pool}
    chosen = [by_id[k] for k in result.selected]
    rep = risk.report(feas, result.selected, rules, ens, s.cvar_alpha, groups_of={c.id: group_of(plan, c) for c in pool})
    tz = ZoneInfo(plan.location.timezone)
    return {
        "status": result.status, "solver": result.solver, "objective": result.objective, "runtime_ms": round(result.runtime_ms, 1),
        "feasible": result.status in ("OPTIMAL", "FEASIBLE") and not result.dropped_locked,
        "sessions": [{"candidate_id": c.id, "when": explain.when(c.display),
                      "start": datetime.fromtimestamp(c.start_epoch, tz).isoformat(),
                      "end": datetime.fromtimestamp(c.end_epoch, tz).isoformat(),
                      "tentative": bool(c.display.get("provisional")), "kept": c.id in current,
                      "goal_id": goal_for(plan, c).id, "activity": goal_for(plan, c).activity} for c in chosen],
        "scheduled": len(chosen), "shortfall": result.shortfall,
        "total_utility": round(sum((c.score or 0) for c in chosen), 4),
        "changes": len(current - set(result.selected)),
        "risk": {k: rep.get(k) for k in ("available", "method", "p_goal_met", "goal_met_frequency", "expected_shortfall", "cvar",
                                         "worst_case_loss", "expected_sessions_ok")},
        "reasons": result.reasons,
        "risk_aversion": lam, "stability_weight": beta,
    }


def alternatives(db: Session, plan: Plan) -> dict[str, Any]:
    out = []
    for name, meta in risk.PROFILES.items():
        sol = _solve(db, plan, name)
        out.append({"profile": name, **meta, **sol})
    ens = ensemble.by_id(db, plan.ensemble_snapshot_id)
    return {"plan_id": plan.id, "current_profile": plan.profile or "balanced",
            "risk_available": ens is not None, "alternatives": out,
            "note": None if ens else "No ensemble forecast: risk-based profiles fall back to the deterministic forecast."}


def what_if(db: Session, plan: Plan, candidate_id: int) -> dict[str, Any]:
    """Re-solve with `candidate_id` forced in and compare with the current schedule."""
    cand = next((c for c in plan.candidates if c.id == candidate_id), None)
    if cand is None:
        raise LookupError("That window isn't part of this plan")
    tz = ZoneInfo(plan.location.timezone)
    profile = plan.profile or "balanced"
    base = _solve(db, plan, profile)
    if not cand.eligible:
        return {"candidate_id": candidate_id, "when": explain.when(cand.display), "feasible": False,
                "reason": "This window breaks a hard limit: " + "; ".join(cand.violations or []) + ". Hard limits are never relaxed.",
                "baseline": base}
    if cand.start_epoch <= datetime.now(timezone.utc).timestamp():
        return {"candidate_id": candidate_id, "when": explain.when(cand.display), "feasible": False,
                "reason": "This window has already started.", "baseline": base}
    forced = _solve(db, plan, profile, forced_extra={candidate_id})
    current = {s.candidate_id for s in plan.sessions}
    new_ids = {s["candidate_id"] for s in forced["sessions"]}
    return {
        "candidate_id": candidate_id, "when": explain.when(cand.display),
        "start": datetime.fromtimestamp(cand.start_epoch, tz).isoformat(),
        "feasible": forced["feasible"],
        "objective_difference": None if forced["objective"] is None or base["objective"] is None else round(forced["objective"] - base["objective"], 4),
        "goal": {"baseline_scheduled": base["scheduled"], "with_this_time": forced["scheduled"], "target": plan_rules(plan).total_target},
        "weather_risk": {"baseline": base["risk"], "with_this_time": forced["risk"]},
        "required_changes": {
            "removed": [s for s in base["sessions"] if s["candidate_id"] not in new_ids],
            "added": [s for s in forced["sessions"] if s["candidate_id"] not in current],
        },
        "baseline": base, "with_this_time": forced,
    }


# ── Solver comparison ──────────────────────────────────────────────────────

SOLVERS = [
    ("greedy", "Greedy deterministic baseline"),
    ("deterministic", "Deterministic CP-SAT (legacy penalty objective)"),
    ("lexicographic", "Lexicographic CP-SAT (sessions first, then utility)"),
    ("stochastic", "Scenario-based stochastic CP-SAT (expected scenario utility)"),
    ("cvar", "CVaR-aware CP-SAT"),
    ("stability", "Stability-aware replanning (CVaR + modification costs)"),
]


def compare_solvers(pool: list[optimizer.OptCandidate], rules: optimizer.Constraints, scen: optimizer.ScenarioModel | None,
                    bonus: dict[int, float], time_limit: float = 5.0) -> list[dict[str, Any]]:
    """Run every solver on the same input and evaluate all schedules with the same exact metrics."""
    rows = []
    no_risk = None if scen is None else optimizer.ScenarioModel(scen.feasible, scen.members, scen.alpha, 0.0,
                                                                scen.probabilities, scen.utilities)
    for name, label in SOLVERS:
        if name in ("stochastic", "cvar", "stability") and scen is None:
            rows.append({"solver": name, "label": label, "available": False, "reason": "needs ensemble scenarios"})
            continue
        if name == "greedy":
            r = optimizer.greedy(pool, rules)
        elif name == "deterministic":
            r = optimizer.solve(pool, rules, time_limit, mode="penalty")
        elif name == "lexicographic":
            r = optimizer.solve(pool, rules, time_limit)
        elif name == "stochastic":
            r = optimizer.solve(pool, rules, time_limit, risk=no_risk, expected_utility=True)
        elif name == "cvar":
            r = optimizer.solve(pool, rules, time_limit, risk=scen)
        else:
            r = optimizer.solve(pool, rules, time_limit, risk=scen, bonus=bonus)
        metrics = optimizer.evaluate(r.selected, pool, rules, scen)
        expected = optimizer.evaluate(r.selected, pool, rules, scen, expected=True)["utility"] if scen is not None and scen.utilities else None
        violations = optimizer.validate_schedule([c for c in pool if c.key in r.selected], rules, pool=pool)
        rows.append({
            "solver": name, "label": label, "available": True, "status": r.status, "scheduled": len(r.selected),
            "shortfall": r.shortfall, "violations": len([v for v in violations if v["severity"] == "error"]),
            "utility": metrics["utility"],  # Σ forecast/personalized scores
            "expected_utility": expected,  # Σ_i Σ_w p_w q_iw u_iw (washed-out sessions count 0)
            "expected_feasible_sessions": metrics.get("expected_feasible_sessions"),
            "scenario_shortfall": metrics.get("expected_scenario_shortfall"), "cvar": metrics.get("cvar"),
            "p_goal_met": metrics.get("p_goal_met"),
            "objective": r.objective, "best_bound": r.best_bound, "gap": r.gap,
            "lexicographic_optimal": r.lexicographic_optimal, "runtime_ms": round(r.runtime_ms, 2),
            "selected": r.selected,
        })
    return rows


def plan_solver_comparison(db: Session, plan: Plan) -> dict[str, Any]:
    s = get_settings()
    now = datetime.now(timezone.utc).timestamp()
    current = {x.candidate_id for x in plan.sessions}
    locked = {x.candidate_id for x in plan.sessions if x.locked or x.candidate.start_epoch <= now}
    pool_c = [c for c in plan.candidates if (c.eligible and c.start_epoch > now) or c.id in locked]
    ens = ensemble.by_id(db, plan.ensemble_snapshot_id)
    scen = None
    lam = max(s.risk_aversion, 0.0) or 0.5
    if pool_c and all("scenario_q" in (c.display or {}) for c in pool_c):
        M = len(pool_c[0].display["scenario_q"])
        scen = optimizer.ScenarioModel({c.id: [1 if v == 1 else 0 for v in c.display["scenario_q"]] for c in pool_c}, M,
                                       s.cvar_alpha, lam, utilities={c.id: c.display.get("scenario_u") or [0.0] * M for c in pool_c})
    elif ens is not None:
        limits, preferred = load_preferences(db, type("U", (), {"id": plan.user_id})(), plan.location)
        from . import scenarios

        mat = scenarios.evaluate(ens, [(c.id, c.start_epoch, c.end_epoch, c.features) for c in pool_c], limits, preferred, plan.goal.activity)
        scen = optimizer.ScenarioModel(mat.feasible_matrix(), ens.size, s.cvar_alpha, lam, utilities=mat.utility_matrix())
    pool = _opt(plan, pool_c, "balanced", {}, locked)
    bonus = {c.id: risk.stability_bonus((c.start_epoch - now) / 3600, s.stability_weight) for c in pool_c
             if c.id in current and c.start_epoch > now}
    rules = plan_rules(plan)
    return {"plan_id": plan.id, "candidates": len(pool), "target": rules.total_target,
            "scenarios": None if scen is None else {**(ens.metadata() if ens is not None else {}), "members": scen.members,
                                                    "weights": "uniform 1/M (assumption)"},
            "label": "measured on this plan's real candidates; scenario metrics use the scenario snapshot stored with the plan",
            "solvers": compare_solvers(pool, rules, scen, bonus, s.optimizer_time_limit_seconds)}
