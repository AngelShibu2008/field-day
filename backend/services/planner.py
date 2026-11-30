"""Plan pipeline: forecast → candidates → features → ranking → CP-SAT → validation → explanations."""

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, object_session

from ..config import get_settings
from ..models import (
    AvailabilityException,
    AvailabilityRule,
    Candidate,
    Goal,
    Location,
    OptimizationRun,
    Plan,
    RiskEvaluation,
    PlannedSession,
    Preference,
    User,
)
from ..schemas import PreferredConditions, WeatherLimits
from . import candidates as cand
from . import activities, ensemble, explain, google_calendar, optimizer, risk, scenarios, weather
from . import preferences as prefs
from .ranker import load_active_ranker
from .utility import UtilityRanker, utility

log = logging.getLogger(__name__)
ALTERNATIVES_PER_SESSION = 3


# ── Goal rules ─────────────────────────────────────────────────────────────


def buffers(goal: Goal) -> tuple[int, int]:
    """(before, after) minutes around a session: prep + travel there, travel back."""
    prep = goal.prep_minutes or 0
    travel = goal.travel_minutes or 0
    return prep + travel, travel


def rules_for(goal: Goal) -> optimizer.Constraints:
    per_day = goal.max_sessions_per_day or (1 if goal.separate_days else None)
    return optimizer.Constraints(goal.sessions_per_week, per_day, goal.min_gap_minutes or 0)


def to_opt(c: Any, key: int | None = None, forced: bool = False, group: Any = None) -> optimizer.OptCandidate:
    d = c.display
    return optimizer.OptCandidate(
        key=c.id if key is None else key,
        start_epoch=c.start_epoch,
        end_epoch=c.end_epoch,
        day=d["local_date"],
        score=float(getattr(c, "score", None) or 0.0),
        forced=forced,
        busy_start=d.get("busy_start_epoch"),
        busy_end=d.get("busy_end_epoch"),
        eligible=bool(getattr(c, "eligible", True)) or forced,
        group=group,
    )


def compatible(c: Candidate, others: list[Candidate], plan_or_goal: Any) -> bool:
    """Could `c` sit next to the plan's other sessions? Overlap is checked across all activities;
    recovery and the daily limit only within the same goal (activity-specific).

    Only clashes count here: the weather limits are checked by the callers (eligibility, or an
    explicit override), and the weekly target may be exceeded by a manual pick."""
    if isinstance(plan_or_goal, Plan):
        rules = plan_rules(plan_or_goal)
        grp = lambda x: group_of(plan_or_goal, x)  # noqa: E731
    else:
        rules = rules_for(plan_or_goal)
        grp = lambda x: None  # noqa: E731
    trial = [to_opt(o, group=grp(o)) for o in others] + [to_opt(c, group=grp(c))]
    return not [v for v in optimizer.validate_schedule(trial, rules)
                if v["severity"] == "error" and v["code"] not in ("too_many", "weather")]


def alternatives_for(session_candidate: Candidate, others: list[Candidate], pool: list[Candidate], plan_or_goal: Any) -> list[int]:
    gid = getattr(session_candidate, "goal_id", None)
    ranked = sorted((c for c in pool if c.eligible and getattr(c, "goal_id", None) == gid), key=lambda c: -(c.score or 0))
    taken = {session_candidate.id, *(o.id for o in others)}
    alts = [c.id for c in ranked if c.id not in taken and compatible(c, others, plan_or_goal)]
    return alts[:ALTERNATIVES_PER_SESSION]


def explain_plan_sessions(plan: Plan, sessions: list[PlannedSession], use_llm: bool = False) -> None:
    """Deterministic session text (`use_llm` is accepted for compatibility and ignored)."""
    eligible_count = sum(1 for c in plan.candidates if c.eligible)
    for s in sessions:
        s.explanation = explain.session_explanation(s.candidate, locked=s.locked, eligible_count=eligible_count)


def load_preferences(db: Session, user: User, location: Location) -> tuple[WeatherLimits, PreferredConditions]:
    row = db.scalar(
        select(Preference).where(Preference.user_id == user.id, Preference.location_id == location.id)
    )
    if row is None:
        return WeatherLimits(), PreferredConditions()
    return WeatherLimits(**row.limits), PreferredConditions(**row.preferred)


def effective_preferences(db: Session, user: User, location: Location, goal: Goal | None) -> tuple[WeatherLimits, PreferredConditions]:
    """Location preferences with the goal's per-activity overrides applied on top."""
    limits, preferred = load_preferences(db, user, location)
    if goal is not None and getattr(goal, "limits_override", None):
        limits = WeatherLimits(**{**limits.model_dump(), **goal.limits_override})
    if goal is not None and getattr(goal, "preferred_override", None):
        preferred = PreferredConditions(**{**preferred.model_dump(), **goal.preferred_override})
    return limits, preferred


def _normalize(scores: list[float]) -> list[float]:
    if not scores:
        return []
    lo, hi = min(scores), max(scores)
    if hi - lo < 1e-9:
        return [1.0] * len(scores)
    return [(s - lo) / (hi - lo) for s in scores]


# ── Candidate stage (shared by plans and the /candidates endpoints) ─────────


def build_candidates(
    db: Session, user: User, location: Location, goal: Goal, *, force_refresh: bool = False, now: datetime | None = None
) -> tuple[Any, list[cand.CandidateDraft], PreferredConditions, WeatherLimits]:
    settings = get_settings()
    snapshot = weather.get_forecast(db, location, force_refresh=force_refresh)
    limits, preferred = effective_preferences(db, user, location, goal)
    rules = list(db.scalars(select(AvailabilityRule).where(AvailabilityRule.user_id == user.id)))
    # manual commitments use their local date/times; Google ones enter through `busy` (exact UTC epochs)
    exceptions = list(db.scalars(select(AvailabilityException).where(
        AvailabilityException.user_id == user.id,
        (AvailabilityException.source == "manual") | AvailabilityException.source.is_(None),
        AvailabilityException.excluded.is_not(True))))
    before, after = buffers(goal)
    now = now or datetime.now(timezone.utc)
    horizon_end = int(now.timestamp()) + (settings.planning_horizon_days + 1) * 86400
    busy = google_calendar.busy_intervals(db, user.id, int(now.timestamp()), horizon_end)
    drafts = cand.generate(
        snapshot.values, rules, exceptions, goal.duration_minutes, limits, preferred,
        settings.candidate_step_minutes, now, settings.planning_horizon_days,
        before, after, busy,
    )
    from .radar import service as radar_service

    try:  # radar features + fused rain probability for windows inside the nowcast horizon
        info = radar_service.annotate_candidates(db, location, drafts, limits, now)
    except Exception as exc:  # radar must never break planning
        log.warning("Radar annotation failed: %s", type(exc).__name__)
        info = {"used": False, "reason": "radar processing failed"}
    snapshot.radar_info = info  # transient (not persisted on the snapshot row)
    for d in drafts:
        d.display.setdefault("radar", {k: d.features[k] for k in ("radar_p_rain", "radar_max_mmh", "radar_weight", "precip_prob_fused") if k in d.features} or None)
    return snapshot, drafts, preferred, limits


def score_drafts(
    db: Session, drafts: list[cand.CandidateDraft], preferred: PreferredConditions, activity: str,
    user: User | None = None, *, explore: bool = False, seed: int | None = None,
) -> tuple[Any, dict[int, float]]:
    """Attach utility breakdowns; return the ranker and score per draft (keyed by id(draft)).

    Ranker order: an active offline LightGBM model, else the user's learned Bayesian preferences
    (Thompson-sampled when `explore`), else the deterministic utility. Only eligible (or locked)
    windows are scored, so exploration never touches a window that breaks a hard limit.
    """
    ranker = load_active_ranker(db, activity)
    if isinstance(ranker, UtilityRanker) and user is not None:
        ranker = prefs.learned_ranker(db, user.id, activity, preferred, explore=explore, seed=seed) or ranker
    for d in drafts:
        d.display["utility"] = utility(d.features, preferred, activity).as_dict()
    pool = [d for d in drafts if d.eligible or d.forced]
    if isinstance(ranker, prefs.BayesianRanker):
        details = ranker.details([d.features for d in pool])
        scores = {}
        for d, info in zip(pool, details):
            d.display["preference"] = {k: v for k, v in info.items() if k != "score"}
            scores[id(d)] = info["score"]
    elif isinstance(ranker, UtilityRanker):
        scores = {id(d): d.display["utility"]["total"] for d in pool}
    else:  # learned scores are only comparable within this request
        raw = _normalize(ranker.score([d.features for d in pool], preferred))
        scores = {id(d): s * d.display["utility"]["confidence"] for d, s in zip(pool, raw)}
    return ranker, scores


# ── Plan building ──────────────────────────────────────────────────────────


def goals_of(plan: Plan) -> list[Goal]:
    if not isinstance(plan, Plan):  # lightweight stand-ins (tests, exports)
        return [plan.goal]
    ids = plan.goal_ids or [plan.goal_id]
    sess = object_session(plan)
    return [plan.goal if gid == plan.goal_id else sess.get(Goal, gid) for gid in ids]


def is_multi(plan: Plan) -> bool:
    return bool(getattr(plan, "goal_ids", None) and len(plan.goal_ids) > 1)


def goal_rules(goals: list[Goal]) -> optimizer.Constraints:
    """Single goal → its own rules (unchanged behaviour). Several → one group per goal; stage-1
    weights are tiered by priority so a higher priority always fills first: w = (T + 1)^(p − 1)."""
    if len(goals) == 1:
        return rules_for(goals[0])
    T = sum(g.sessions_per_week for g in goals) + 1
    return optimizer.multi({
        g.id: optimizer.GroupRule(g.sessions_per_week, rules_for(g).max_per_day, g.min_gap_minutes or 0,
                                  T ** ((g.priority or 2) - 1))
        for g in goals
    })


def plan_rules(plan: Plan) -> optimizer.Constraints:
    return goal_rules(goals_of(plan))


def group_of(plan: Plan, c: Any) -> Any:
    return (getattr(c, "goal_id", None) or plan.goal_id) if is_multi(plan) else None


def goal_for(plan: Plan, c: Any) -> Goal:
    if not isinstance(plan, Plan):
        return plan.goal
    gid = getattr(c, "goal_id", None) or plan.goal_id
    return next((g for g in goals_of(plan) if g.id == gid), plan.goal)


def location_for(db: Session, user: User, goal: Goal, default: Location) -> Location:
    if goal.location_id:
        loc = db.get(Location, goal.location_id)
        if loc is not None and loc.user_id == user.id:
            return loc
    return default


def build_plan(
    db: Session,
    user: User,
    location: Location,
    goal: Goal,
    *,
    parent: Plan | None = None,
    status: str = "draft",
    force_refresh: bool = False,
    profile: str = "balanced",
    allow_lock_repair: bool = False,
    goals: list[Goal] | None = None,
) -> Plan:
    """Build and persist a plan for one goal or several goals jointly.

    Joint plans: each goal has its own location, preferences, ranker (activity-specific) and
    weather scenarios; one CP-SAT model chooses all sessions (no overlap across activities,
    recovery/daily limits per activity, priority-tiered goal filling).
    With a `parent`: its locked sessions are kept (re-evaluated on the new forecast), sessions
    that already started and weren't cancelled count toward their goal, and when the parent is
    accepted its sessions get a stability bonus (larger for near-term ones).
    `profile` selects the objective (see services/risk.PROFILES).
    """
    if profile not in risk.PROFILES:
        raise ValueError(f"unknown profile {profile}")
    settings = get_settings()
    now = datetime.now(timezone.utc)
    goals = goals or [goal]
    goals = [goal] + [g for g in goals if g.id != goal.id]
    multi_goal = len(goals) > 1
    seed = prefs.plan_seed(db, user.id)
    lam, beta = risk.profile_params(profile)
    cancelled = ("weather_cancelled", "calendar_cancelled", "not_completed", "rejected")
    parent_goal = lambda s: s.goal_id or parent.goal_id  # noqa: E731

    drafts: list[Any] = []
    safety_released: list[str] = []
    score_of: dict[int, float] = {}
    rankers: dict[int, Any] = {}
    goal_loc: dict[int, Location] = {}
    snapshots: dict[int, Any] = {}
    ensembles: dict[int, Any] = {}
    matrices: dict[int, Any] = {}
    goal_prefs: dict[int, tuple] = {}
    for g in goals:
        loc = location_for(db, user, g, location)
        goal_loc[g.id] = loc
        snapshot, g_drafts, preferred, limits = build_candidates(db, user, loc, g, force_refresh=force_refresh, now=now)
        snapshots[g.id] = snapshot
        goal_prefs[g.id] = (preferred, limits)
        before, after = buffers(g)
        if parent is not None:
            by_window = {(d.start_epoch, d.end_epoch): d for d in g_drafts}
            for s in parent.sessions:
                if parent_goal(s) != g.id:
                    continue
                started = s.candidate.start_epoch <= now.timestamp()
                if started and s.outcome in cancelled:
                    continue
                if not s.locked and not started:
                    continue
                old = s.candidate
                key = (old.start_epoch, old.end_epoch)
                draft = by_window.get(key) or cand.evaluate_epoch_window(
                    snapshot.values, old.start_epoch, old.end_epoch, limits, preferred, now,
                    settings.planning_horizon_days, before, after,
                )
                if draft is None:  # outside the new horizon: keep the old snapshot
                    draft = cand.CandidateDraft(old.start_epoch, old.end_epoch, dict(old.features), dict(old.display),
                                                old.eligible, list(old.violations or []))
                hazards = [] if started else (draft.display or {}).get("safety") or []
                if hazards:  # a pick that became unsafe is not kept; the optimizer may move it
                    safety_released.append(f"{explain.when(draft.display)} ({'; '.join(hazards)})")
                    continue
                draft.forced = True
                if key not in by_window:
                    g_drafts.append(draft)
                    by_window[key] = draft
        for d in g_drafts:
            d.goal_id = g.id
        ranker, g_scores = score_drafts(db, g_drafts, preferred, g.activity, user, explore=True, seed=seed + g.id)
        rankers[g.id] = ranker
        score_of.update(g_scores)
        drafts.extend(g_drafts)
        if loc.id not in ensembles:
            ensembles[loc.id] = ensemble.get(db, loc, settings.planning_horizon_days + 1, force_refresh=force_refresh)

    pool = [d for d in drafts if d.eligible or d.forced]
    rank_of: dict[int, int] = {}
    for g in goals:
        mine = sorted((d for d in pool if d.goal_id == g.id), key=lambda d: -score_of[id(d)])
        rank_of.update({id(d): r for r, d in enumerate(mine, start=1)})

    # Weather scenarios per goal location; member columns must align across locations
    # (GEFS member k is one global model trajectory, so the same id is the same scenario).
    member_ids = None
    for loc_id, ens in ensembles.items():
        if ens is not None:
            member_ids = ens.member_ids if member_ids is None else [m for m in member_ids if m in ens.member_ids]
    scen_note = None
    if member_ids is not None and any(e is None for e in ensembles.values()):
        scen_note = "Some goal locations have no ensemble forecast; their windows count as unknown (washed out) in risk terms."
    feas: dict[int, list[int | None]] = {}
    utils: dict[int, list[float]] = {}
    if member_ids:
        for g in goals:
            ens = ensembles[goal_loc[g.id].id]
            idx = [i for i, d in enumerate(pool) if d.goal_id == g.id]
            preferred, limits = goal_prefs[g.id]
            if ens is None:
                for i in idx:
                    feas[i], utils[i] = [None] * len(member_ids), [0.0] * len(member_ids)
                continue
            cols = [ens.member_ids.index(m) for m in member_ids]
            mat = scenarios.evaluate(ens, [(i, pool[i].start_epoch, pool[i].end_epoch, pool[i].features) for i in idx],
                                     limits, preferred, g.activity)
            for i in idx:
                cs = mat.candidates[i]
                feas[i] = [cs.feasible[c] for c in cols]
                utils[i] = [max(0.0, min(1.0, cs.realized[c] or 0.0)) for c in cols]
                pool[i].display["risk"] = {**cs.summary, "p_feasible": cs.summary.get("feasibility_fraction"), "members": len(member_ids)}
                pool[i].display["scenario_q"] = feas[i]
                pool[i].display["scenario_u"] = [round(u, 4) for u in utils[i]]

    # Stability: keep the accepted parent's future sessions unless something is clearly better
    keep: dict[tuple[int, int, int], float] = {}
    if parent is not None and parent.status == "accepted":
        for s in parent.sessions:
            hours = (s.candidate.start_epoch - now.timestamp()) / 3600
            if hours > 0:
                keep[(parent_goal(s), s.candidate.start_epoch, s.candidate.end_epoch)] = risk.stability_bonus(hours, beta)

    rules = goal_rules(goals)
    goal_by_id = {g.id: g for g in goals}
    opt = []
    for i, d in enumerate(pool):
        p_ok = (d.display.get("risk") or {}).get("p_feasible")
        sc = risk.profile_score(profile, score_of[id(d)], d.display.get("utility"),
                                float(d.features.get("days_ahead", 0)), settings.planning_horizon_days, p_ok)
        opt.append(optimizer.OptCandidate(i, d.start_epoch, d.end_epoch, d.display["local_date"], min(max(sc, 0.0), 1.0),
                                          d.forced, d.busy_start, d.busy_end, d.eligible, d.goal_id if multi_goal else None))
    bonus = {i: keep[(d.goal_id, d.start_epoch, d.end_epoch)] for i, d in enumerate(pool) if (d.goal_id, d.start_epoch, d.end_epoch) in keep}
    scenario = None
    if member_ids and lam > 0:
        scenario = optimizer.ScenarioModel({i: [1 if v == 1 else 0 for v in feas[i]] for i in feas}, len(member_ids),
                                           settings.cvar_alpha, lam, utilities=utils)
    result = optimizer.solve(opt, rules, settings.optimizer_time_limit_seconds, risk=scenario, bonus=bonus,
                             allow_lock_repair=allow_lock_repair, expected_utility=profile in ("weather_first", "reliability_first"))
    if result.status == "LOCK_CONFLICT":
        db.rollback()
        raise optimizer.LockConflictError([
            {**c, "windows": [explain.when(pool[k].display) for k in c["keys"]]} for c in result.lock_conflicts])
    baseline = optimizer.greedy(opt, rules, bonus)
    if result.status == "INVALID":  # independent validation of the solver output; should never trigger
        raise RuntimeError("Optimizer returned an invalid schedule: " + "; ".join(result.reasons))
    chosen = {id(pool[k]) for k in result.selected}

    # Persist
    version = (
        db.scalar(select(func.max(Plan.version)).where(Plan.user_id == user.id, Plan.goal_id == goal.id)) or 0
    ) + 1
    primary_snapshot = snapshots[goal.id]
    forecast = primary_snapshot.values
    forecast_days = [date.fromisoformat(d["date"]) for d in forecast["days"]]
    days = forecast_days + [date.fromisoformat(d.display["local_date"]) for d in drafts]
    ranker_names = sorted({r.name for r in rankers.values()})
    primary_ens = ensembles.get(goal_loc[goal.id].id)
    plan = Plan(
        user_id=user.id,
        location_id=goal_loc[goal.id].id,
        goal_id=goal.id,
        goal_ids=[g.id for g in goals] if multi_goal else None,
        range_start=min(days),
        range_end=max(days),
        status=status,
        version=version,
        parent_plan_id=parent.id if parent else None,
        model_version_id=rankers[goal.id].model_version_id,
        ranker_name=ranker_names[0] if len(ranker_names) == 1 else "+".join(ranker_names),
        forecast_snapshot_id=primary_snapshot.id,
        ensemble_snapshot_id=primary_ens.snapshot_id if primary_ens is not None else None,
        profile=profile,
    )
    db.add(plan)
    db.flush()

    rows: dict[int, Candidate] = {}
    for d in drafts:
        row = Candidate(
            plan_id=plan.id, goal_id=d.goal_id, start_epoch=d.start_epoch, end_epoch=d.end_epoch,
            features=d.features, display=d.display, eligible=d.eligible, violations=d.violations,
            score=score_of.get(id(d)), rank=rank_of.get(id(d)),
        )
        plan.candidates.append(row)
        rows[id(d)] = row
    db.flush()

    selected = sorted((rows[i] for i in chosen), key=lambda c: c.start_epoch)
    locked_windows = {(d.goal_id, d.start_epoch, d.end_epoch) for d in drafts if d.forced and d.display is not None}
    dropped = {(pool[k].goal_id, pool[k].start_epoch, pool[k].end_epoch) for k in result.dropped_locked}
    sessions = []
    for c in selected:
        k = (c.goal_id, c.start_epoch, c.end_epoch)
        s = PlannedSession(candidate=c, goal_id=c.goal_id, locked=k in locked_windows and k not in dropped)
        plan.sessions.append(s)
        sessions.append(s)
    refresh_alternatives(plan)

    before, after = buffers(goal)
    db.add(OptimizationRun(
        plan_id=plan.id,
        solver=result.solver,
        status=result.status,
        objective=result.objective,
        best_bound=result.best_bound,
        runtime_ms=result.runtime_ms,
        selected=len(result.selected),
        target=result.target,
        shortfall=result.shortfall,
        greedy_objective=baseline.utility,
        greedy_selected=len(baseline.selected),
        details={
            "reasons": result.reasons,
            "mode": result.mode,
            "lexicographic_optimal": result.lexicographic_optimal,
            "stages": result.stages,
            "utility": result.utility,
            "gap": result.gap,
            "validation": result.violations,
            "greedy": {"selected": len(baseline.selected), "utility": baseline.utility, "shortfall": baseline.shortfall},
            "constraints": {"max_per_day": rules.max_per_day, "recovery_minutes": rules.recovery_minutes,
                            "before_buffer_minutes": before, "after_buffer_minutes": after},
            "goals": [{"goal_id": g.id, "activity": g.activity, "label": activities.label(g.activity) if not g.label else g.label,
                       "target": g.sessions_per_week, "priority": g.priority or 2, "location_id": goal_loc[g.id].id,
                       "recovery_minutes": g.min_gap_minutes or 0, "max_per_day": rules_for(g).max_per_day,
                       "ranker": rankers[g.id].name,
                       "scheduled": sum(1 for c in selected if c.goal_id == g.id)} for g in goals],
            "candidates": len(drafts),
            "eligible": sum(1 for d in drafts if d.eligible),
            "feature_schema_version": cand.FEATURE_SCHEMA_VERSION,
            "ranker": plan.ranker_name,
            "profile": profile,
            "radar": getattr(primary_snapshot, "radar_info", None),
            "risk": result.risk,
            "scenario_members": member_ids,
            "scenario_note": scen_note,
            "risk_model": f"ensemble ({len(member_ids)} members, uniform weights), CVaR α={settings.cvar_alpha}, λ={lam}" if scenario else
                          ("ensemble available, risk weight 0 for this profile" if member_ids else "unavailable: deterministic forecast only"),
            "stability": {"weight": beta, "sessions_with_bonus": len(bonus)},
            "bandit": {"seed": seed, "exploration": getattr(rankers[goal.id], "exploration", 0.0),
                       "safe_margin": getattr(rankers[goal.id], "safe_margin", None)}
                      if isinstance(rankers[goal.id], prefs.BayesianRanker) else None,
        },
    ))

    notes = []
    for g in goals:
        g_drafts = [d for d in drafts if d.goal_id == g.id]
        g_sel = [c for c in selected if c.goal_id == g.id]
        n = _notes(result, g_drafts, g_sel, g, rules_for(g), snapshots[g.id].values,
                   [date.fromisoformat(d["date"]) for d in snapshots[g.id].values["days"]], settings.planning_horizon_days,
                   label=(g.label or activities.label(g.activity)) if multi_goal else None)
        if n:
            notes.append(n)
    if scen_note:
        notes.append(scen_note)
    if safety_released:
        notes.append("A time you picked is no longer safe in the latest forecast, so it wasn't kept: "
                     + ", ".join(safety_released) + ".")
    plan.notes = " ".join(dict.fromkeys(notes)) or None
    explain_plan_sessions(plan, sessions)
    db.flush()
    past = {(parent_goal(s), s.candidate.start_epoch, s.candidate.end_epoch): s.outcome for s in parent.sessions} if parent is not None else {}
    for s in sessions:
        k = (s.goal_id, s.candidate.start_epoch, s.candidate.end_epoch)
        if s.candidate.start_epoch <= now.timestamp() and k in past:
            s.outcome = past[k]
    if member_ids:
        feas_by_cid = {rows[id(pool[i])].id: feas[i] for i in feas}
        rep_ = risk.report(feas_by_cid, [s.candidate.id for s in sessions], rules, primary_ens,
                           settings.cvar_alpha, groups_of={c.id: group_of(plan, c) for c in selected})
        db.add(RiskEvaluation(plan_id=plan.id, method=rep_["method"], ensemble_snapshot_id=plan.ensemble_snapshot_id,
                              alpha=settings.cvar_alpha, members=len(member_ids), expected_shortfall=rep_.get("expected_shortfall"),
                              cvar=rep_.get("cvar"), p_goal_met=rep_.get("p_goal_met"),
                              details={k: v for k, v in rep_.items() if k != "sessions"}))
    r0 = rankers[goal.id]
    prefs.log_impressions(db, plan, seed if isinstance(r0, prefs.BayesianRanker) else None, getattr(r0, "exploration", None))
    db.commit()
    return plan


def _notes(result, drafts, selected, goal, rules, forecast, forecast_days, horizon, label: str | None = None) -> str:
    notes: list[str] = []
    prefix = f"{label}: " if label else ""
    if forecast.get("stale"):
        notes.append("The weather provider could not be reached, so this plan uses the last saved forecast.")
    notes.extend(result.reasons)
    if len(selected) < goal.sessions_per_week:
        eligible = [d for d in drafts if d.eligible]
        days = len({d.display["local_date"] for d in eligible})
        reason = f"{len(eligible)} of {len(drafts)} windows in the next {horizon} days fit your availability, daylight and weather limits"
        if rules.max_per_day is not None:
            reason += f", spread over {days} day(s), with at most {rules.max_per_day} per day"
        notes.append(
            f"{prefix}Scheduled {len(selected)} of {goal.sessions_per_week}: {reason}. "
            "Widen your planning hours, reduce buffers or loosen your limits to fit more."
        )
    tentative = sum(1 for c in selected if c.display.get("provisional"))
    if tentative:
        notes.append(
            f"{prefix}The weather forecast covers {len(forecast_days)} days, so {tentative} "
            f"{'session is' if tentative == 1 else 'sessions are'} tentative on later days. "
            "Check the latest forecast closer to the day to confirm or move "
            f"{'it' if tentative == 1 else 'them'}."
        )
    return " ".join(notes)


# ── Session edits (used by the API and by confirmed assistant proposals) ────


class PlanEditError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


def ensure_editable(plan: Plan) -> None:
    if plan.status == "superseded":
        raise PlanEditError("This plan was replaced by a newer version. Open your current plan.")


def soft_violations(c: Candidate) -> list[str]:
    """The user's own weather/daylight limits a window breaks (overridable by a manual pick)."""
    return [v for v in (c.violations or []) if not v.startswith("unsafe: ")]


def usable_candidate(db: Session, plan: Plan, candidate_id: int, others: list[Candidate], goal_id: int | None = None,
                     override: bool = False) -> Candidate:
    """A window a session may move to: in this plan (same goal), safe, not started, no clash, and
    within the user's weather limits unless the user explicitly overrides them (`override`).

    Mandatory (never overridable): safety hazards, the session's own activity, start in the
    future, and no clash with other sessions (overlap, buffers, recovery, per-day limit).
    Calendar commitments and planning hours are already excluded when windows are generated.
    """
    c = db.get(Candidate, candidate_id)
    if c is None or c.plan_id != plan.id:
        raise PlanEditError("That time isn't part of this plan", 404)
    if goal_id is not None and (c.goal_id or plan.goal_id) != goal_id:
        raise PlanEditError("That window belongs to a different activity.")
    hazards = cand.hazards_of(c)
    if hazards:
        raise PlanEditError("That time isn't safe, so it can't be chosen: " + "; ".join(hazards))
    if not c.eligible and not override:
        raise PlanEditError("That time breaks one of your weather or daylight limits: " + "; ".join(soft_violations(c))
                            + ". Choose it anyway to override your limits for this session.")
    if c.start_epoch <= datetime.now(timezone.utc).timestamp():
        raise PlanEditError("That time has already started. Pick a later one.")
    if not compatible(c, others, plan):
        rule = " or breaks the per-day limit" if rules_for(goal_for(plan, c)).max_per_day else ""
        raise PlanEditError(f"That time overlaps another session (including buffers and recovery){rule}.")
    return c


RECOMMENDED_PER_DAY = 2  # best in-limit windows per day and activity shown in the Recommended view
RISK_WARNING_P_FEASIBLE = 0.7  # warn when fewer ensemble scenarios than this keep the window in-limit


def plan_options(plan: Plan, serialize: Any, session_id: int | None = None, goal_id: int | None = None) -> dict[str, Any]:
    """Every day of the planning horizon and every window, classified for manual picking.

    Classification only: it never changes the plan. The optimizer's own choice is untouched;
    `recommended` marks the best in-limit windows so the UI can offer a Recommended view.
    `serialize(candidate)` gives each slot the same fields as the plan endpoints.
    """
    tz = ZoneInfo(plan.location.timezone)
    now = datetime.now(timezone.utc).timestamp()
    moving = next((s for s in plan.sessions if s.id == session_id), None) if session_id is not None else None
    if session_id is not None and moving is None:
        raise PlanEditError("That session isn't in this plan", 404)
    want_goal = (moving.goal_id or moving.candidate.goal_id or plan.goal_id) if moving else goal_id
    others = [s.candidate for s in plan.sessions if s is not moving]
    taken = {s.candidate_id: s for s in plan.sessions}
    goals = {g.id: g for g in goals_of(plan)}

    def gid(c: Candidate) -> int:
        return c.goal_id or plan.goal_id

    pool = [c for c in plan.candidates if c.start_epoch > now and (want_goal is None or gid(c) == want_goal)]
    # Recommended: the best in-limit windows per (day, activity) by the plan's own score.
    best_per_day: dict[tuple[str, int], list[Candidate]] = {}
    for c in sorted((c for c in pool if c.eligible), key=lambda c: -(c.score or 0)):
        key = (c.display.get("local_date"), gid(c))
        best_per_day.setdefault(key, [])
        if len(best_per_day[key]) < RECOMMENDED_PER_DAY and c.id not in taken and compatible(c, others, plan):
            best_per_day[key].append(c)
    recommended = {c.id for lst in best_per_day.values() for c in lst}

    by_day: dict[str, list[dict[str, Any]]] = {}
    for c in sorted(pool, key=lambda c: (c.start_epoch, gid(c))):
        hazards = cand.hazards_of(c)
        blocked: list[str] = []
        status = "ok"
        if moving is not None and c.id == moving.candidate_id:
            status = "current"
        elif c.id in taken:
            status, blocked = "taken", ["already in your plan"]
        elif hazards:
            status, blocked = "blocked", [f"unsafe: {h}" for h in hazards]
        elif not compatible(c, others, plan):
            g = goals.get(gid(c))
            rule = " or daily limit" if g is not None and rules_for(g).max_per_day else ""
            status, blocked = "blocked", [f"too close to another session (overlap, buffers, recovery{rule})"]
        elif not c.eligible:
            status = "warning"
        elif c.id in recommended:
            status = "recommended"
        risk = (c.display or {}).get("risk") or {}
        p_ok = risk.get("p_feasible")
        risk_warning = (f"Only {round(p_ok * 100)}% of forecast scenarios keep this time within your limits"
                        if isinstance(p_ok, (int, float)) and p_ok < RISK_WARNING_P_FEASIBLE and status != "blocked" else None)
        g = goals.get(gid(c))
        by_day.setdefault(c.display.get("local_date"), []).append({
            **serialize(c),
            "status": status,
            "selectable": status in ("recommended", "ok", "warning"),
            "needs_override": status == "warning",
            "warnings": soft_violations(c) if status == "warning" else [],
            "blocked_reasons": blocked,
            "risk_warning": risk_warning,
            "suitability": (c.display.get("utility") or {}).get("total"),
            "activity_label": (g.label or activities.label(g.activity)) if g else None,
        })

    s = get_settings()
    today = datetime.fromtimestamp(now, tz).date()
    days = []
    order = {"recommended": 0, "ok": 1, "warning": 2}
    for i in range(s.planning_horizon_days):
        d = (today + timedelta(days=i)).isoformat()
        slots = by_day.get(d, [])
        choosable = [x for x in slots if x["selectable"]]
        best = min(choosable, key=lambda x: (order[x["status"]], -(x["suitability"] or 0), x["start"]), default=None)
        if slots:
            unsafe = any(x["status"] == "blocked" and x["blocked_reasons"][0].startswith("unsafe") for x in slots)
            if choosable:
                note = None
            elif any(x["status"] in ("taken", "current") for x in slots) or not unsafe:
                note = "Another session already uses this day (your one-per-day, recovery or overlap rules)."
            else:
                first = next(x for x in slots if x["blocked_reasons"] and x["blocked_reasons"][0].startswith("unsafe"))
                note = "Not safe to go: " + first["blocked_reasons"][0].removeprefix("unsafe: ") + "."
        elif d < plan.range_start.isoformat() or d > plan.range_end.isoformat():
            note = "Outside this plan's dates. Re-plan to include this day."
        else:
            note = "No open window: outside your planning hours, busy in your calendar, or already over."
        days.append({
            "date": d,
            "slots": slots,
            "best_candidate_id": best["id"] if best else None,
            "best_status": best["status"] if best else None,
            "recommended_ids": [x["id"] for x in slots if x["status"] == "recommended"],
            "note": note,
        })
    return {"plan_id": plan.id, "session_id": session_id, "goal_id": want_goal, "timezone": tz.key, "days": days}


def refresh_alternatives(plan: Plan) -> None:
    chosen = [s.candidate for s in plan.sessions]
    for s in plan.sessions:
        rest = [c for c in chosen if c is not s.candidate]
        s.alternative_ids = alternatives_for(s.candidate, rest, plan.candidates, plan)


def move_session(db: Session, plan: Plan, session: PlannedSession, candidate_id: int, source: str = "user",
                 override: bool = False) -> None:
    """Move a session to another window; the user's pick is locked so refreshes keep it."""
    ensure_editable(plan)
    others = [s.candidate for s in plan.sessions if s.id != session.id]
    old = session.candidate
    session.candidate = usable_candidate(db, plan, candidate_id, others,
                                         session.goal_id or session.candidate.goal_id or plan.goal_id, override)
    session.locked = True
    refresh_alternatives(plan)
    explain_plan_sessions(plan, [session])
    prefs.record_interaction(db, plan, "moved", session_id=session.id, candidate=session.candidate,
                             moved_from=old, source=source)
    prefs.log_impressions(db, plan)


def add_session(db: Session, plan: Plan, candidate_id: int, source: str = "user", override: bool = False) -> PlannedSession:
    ensure_editable(plan)
    others = [s.candidate for s in plan.sessions]
    if any(c.id == candidate_id for c in others):
        raise PlanEditError("That time is already in your plan")
    c = usable_candidate(db, plan, candidate_id, others, override=override)
    session = PlannedSession(candidate=c, goal_id=c.goal_id, locked=True)
    plan.sessions.append(session)
    refresh_alternatives(plan)
    db.flush()
    explain_plan_sessions(plan, [session])
    prefs.record_interaction(db, plan, "added", session_id=session.id, candidate=session.candidate, source=source)
    prefs.log_impressions(db, plan)
    return session


def remove_session(db: Session, plan: Plan, session: PlannedSession, source: str = "user") -> None:
    ensure_editable(plan)
    prefs.record_interaction(db, plan, "rejected", session_id=session.id, candidate=session.candidate, source=source)
    plan.sessions.remove(session)
    refresh_alternatives(plan)
    prefs.log_impressions(db, plan)


# ── Plan-level explanation ─────────────────────────────────────────────────


def explain_plan(plan: Plan, limit: int = 10) -> dict[str, Any]:
    tz = ZoneInfo(plan.location.timezone)
    rules = plan_rules(plan)
    sessions = sorted(plan.sessions, key=lambda s: s.candidate.start_epoch)
    selected = [to_opt(s.candidate, group=group_of(plan, s.candidate)) for s in sessions]
    label_of = lambda c: (goal_for(plan, c).label or activities.label(goal_for(plan, c).activity)).lower()  # noqa: E731
    labels = {s.candidate.id: f"{label_of(s.candidate)} {i + 1} ({explain.when(s.candidate.display)})" for i, s in enumerate(sessions)}
    chosen_ids = {s.candidate_id for s in sessions}
    worst_rank: dict[Any, int] = {}
    for s in sessions:
        gk = s.candidate.goal_id or plan.goal_id
        worst_rank[gk] = max(worst_rank.get(gk, 0), s.candidate.rank or 0)

    not_chosen = []
    for c in sorted((c for c in plan.candidates if c.rank and c.id not in chosen_ids), key=lambda c: c.rank):
        if len(not_chosen) >= limit:
            break
        if c.rank > worst_rank.get(c.goal_id or plan.goal_id, 0):
            continue
        if c.start_epoch <= datetime.now(timezone.utc).timestamp():
            continue
        not_chosen.append({
            "candidate_id": c.id,
            "when": explain.when(c.display),
            "rank": c.rank,
            "score": c.score,
            "reason": explain.why_not_selected(to_opt(c, group=group_of(plan, c)), selected, rules, labels),
        })
    ineligible = [
        {"candidate_id": c.id, "when": explain.when(c.display), "violations": c.violations}
        for c in plan.candidates if not c.eligible
    ][:limit]
    run = max(plan.optimization_runs, key=lambda r: r.id, default=None) if hasattr(plan, "optimization_runs") else None
    return {
        "plan_id": plan.id,
        "sessions": [
            {
                "session_id": s.id,
                "candidate_id": s.candidate_id,
                "when": explain.when(s.candidate.display),
                "start": datetime.fromtimestamp(s.candidate.start_epoch, tz).isoformat(),
                "locked": s.locked,
                "tentative": bool(s.candidate.display.get("provisional")),
                "rank": s.candidate.rank,
                "score": s.candidate.score,
                "utility": s.candidate.display.get("utility"),
                "explanation": s.explanation,
            }
            for s in sessions
        ],
        "higher_ranked_not_selected": not_chosen,
        "ineligible_examples": ineligible,
        "optimization": None if run is None else {
            "solver": run.solver,
            "status": run.status,
            "objective": run.objective,
            "best_bound": run.best_bound,
            "runtime_ms": run.runtime_ms,
            "selected": run.selected,
            "target": run.target,
            "shortfall": run.shortfall,
            "greedy_baseline": {"objective": run.greedy_objective, "selected": run.greedy_selected},
            "details": run.details,
        },
        "notes": plan.notes,
    }


# ── Accept / refresh ───────────────────────────────────────────────────────


def accept_plan(db: Session, plan: Plan) -> Plan:
    """Accept; every other live plan sharing any of its goals is superseded."""
    mine = set(plan.goal_ids or [plan.goal_id])
    for other in db.scalars(select(Plan).where(Plan.user_id == plan.user_id, Plan.id != plan.id,
                                               Plan.status.in_(("draft", "proposed", "accepted")))):
        if set(other.goal_ids or [other.goal_id]) & mine:
            other.status = "superseded"
    already = plan.status == "accepted"
    plan.status = "accepted"
    if not already:
        for s in plan.sessions:
            prefs.record_interaction(db, plan, "accepted", session_id=s.id, candidate=s.candidate)
    db.commit()
    return plan


def _window(c: Candidate, tz: ZoneInfo) -> dict[str, str]:
    return {
        "start": datetime.fromtimestamp(c.start_epoch, tz).isoformat(),
        "end": datetime.fromtimestamp(c.end_epoch, tz).isoformat(),
    }


def diff_plans(old: Plan, new: Plan) -> list[dict[str, Any]]:
    """Explain how a refreshed plan differs from its parent."""
    tz = ZoneInfo(new.location.timezone)
    new_at = {(c.goal_id or new.goal_id, c.start_epoch, c.end_epoch): c for c in new.candidates}
    old_sessions = sorted(old.sessions, key=lambda s: s.candidate.start_epoch)
    new_sessions = sorted(new.sessions, key=lambda s: s.candidate.start_epoch)
    key = lambda s: (s.goal_id or s.candidate.goal_id or s.plan.goal_id, s.candidate.start_epoch, s.candidate.end_epoch)  # noqa: E731
    old_keys, new_keys = {key(s) for s in old_sessions}, {key(s) for s in new_sessions}

    def why_left(s: PlannedSession) -> str:
        now_c = new_at.get(key(s))
        if now_c is None:
            return "That time has passed or is no longer in your availability."
        if not now_c.eligible:
            return "The updated forecast breaks your limits: " + "; ".join(now_c.violations) + "."
        return "A better-scoring window opened up in the updated forecast."

    changes: list[dict[str, Any]] = []
    for s in new_sessions:
        if key(s) in old_keys:
            changes.append({"type": "unchanged", "session_id": s.id, "after": _window(s.candidate, tz)})
    moved_from = [s for s in old_sessions if key(s) not in new_keys]
    moved_to = [s for s in new_sessions if key(s) not in old_keys]
    for before, after in zip(moved_from, moved_to):
        changes.append({
            "type": "moved", "session_id": after.id,
            "before": _window(before.candidate, tz), "after": _window(after.candidate, tz),
            "reason": why_left(before),
        })
    for before in moved_from[len(moved_to):]:
        changes.append({"type": "removed", "before": _window(before.candidate, tz), "reason": why_left(before)})
    for after in moved_to[len(moved_from):]:
        changes.append({"type": "added", "session_id": after.id, "after": _window(after.candidate, tz),
                        "reason": "A new window fits your goal."})
    return changes


def refresh_plan(db: Session, user: User, plan: Plan, allow_lock_repair: bool = False) -> Plan:
    """Fetch fresh weather and propose a new plan version (status "proposed") with a diff."""
    proposed = build_plan(db, user, plan.location, plan.goal, parent=plan, status="proposed", force_refresh=True,
                          profile=plan.profile or "balanced", allow_lock_repair=allow_lock_repair,
                          goals=[g for g in goals_of(plan) if g.active] or [plan.goal])
    proposed.changes = diff_plans(plan, proposed)
    db.commit()
    return proposed
