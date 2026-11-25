"""Plan pipeline: forecast → candidates → features → ranking → CP-SAT → validation → explanations."""

import logging
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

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
from . import ensemble, explain, google_calendar, optimizer, risk, scenarios, weather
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


def to_opt(c: Any, key: int | None = None, forced: bool = False) -> optimizer.OptCandidate:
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
    )


def compatible(c: Candidate, others: list[Candidate], goal: Goal) -> bool:
    """Could `c` sit next to the plan's other sessions under the goal's rules?"""
    rules = rules_for(goal)
    trial = [to_opt(o) for o in others] + [to_opt(c)]
    rules = optimizer.Constraints(max(rules.target, len(trial)), rules.max_per_day, rules.recovery_minutes)
    return not optimizer.validate(trial, rules)


def alternatives_for(session_candidate: Candidate, others: list[Candidate], pool: list[Candidate], goal: Goal) -> list[int]:
    ranked = sorted((c for c in pool if c.eligible), key=lambda c: -(c.score or 0))
    taken = {session_candidate.id, *(o.id for o in others)}
    alts = [c.id for c in ranked if c.id not in taken and compatible(c, others, goal)]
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
    limits, preferred = load_preferences(db, user, location)
    rules = list(db.scalars(select(AvailabilityRule).where(AvailabilityRule.user_id == user.id)))
    exceptions = list(db.scalars(select(AvailabilityException).where(AvailabilityException.user_id == user.id)))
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
) -> Plan:
    """Build and persist a plan.

    With a `parent`: its locked sessions are kept (re-evaluated on the new forecast), sessions
    that already started and weren't cancelled count toward the goal, and when the parent is
    accepted its sessions get a stability bonus (larger for near-term ones).
    `profile` selects the objective (see services/risk.PROFILES).
    """
    if profile not in risk.PROFILES:
        raise ValueError(f"unknown profile {profile}")
    settings = get_settings()
    now = datetime.now(timezone.utc)
    snapshot, drafts, preferred, limits = build_candidates(db, user, location, goal, force_refresh=force_refresh, now=now)
    forecast = snapshot.values
    before, after = buffers(goal)

    # Locked sessions from the parent plan carry over, re-evaluated against the new forecast.
    if parent is not None:
        by_window = {(d.start_epoch, d.end_epoch): d for d in drafts}
        cancelled = ("weather_cancelled", "calendar_cancelled", "not_completed", "rejected")
        for s in parent.sessions:
            started = s.candidate.start_epoch <= now.timestamp()
            if started and s.outcome in cancelled:
                continue
            if not s.locked and not started:
                continue
            old = s.candidate
            key = (old.start_epoch, old.end_epoch)
            draft = by_window.get(key) or cand.evaluate_epoch_window(
                forecast, old.start_epoch, old.end_epoch, limits, preferred, now,
                settings.planning_horizon_days, before, after,
            )
            if draft is None:  # outside the new horizon: keep the old snapshot
                draft = cand.CandidateDraft(
                    old.start_epoch, old.end_epoch, dict(old.features), dict(old.display),
                    old.eligible, list(old.violations or []),
                )
            draft.forced = True
            if key not in by_window:
                drafts.append(draft)
                by_window[key] = draft

    # Ranking
    seed = prefs.plan_seed(db, user.id)
    ranker, score_of = score_drafts(db, drafts, preferred, goal.activity, user, explore=True, seed=seed)
    pool = [d for d in drafts if d.eligible or d.forced]
    rank_of = {id(d): r for r, d in enumerate(sorted(pool, key=lambda d: -score_of[id(d)]), start=1)}

    # Weather scenarios (ensemble members) for risk-aware optimization
    ens = ensemble.get(db, location, settings.planning_horizon_days + 1, force_refresh=force_refresh)
    feas: dict[int, list[int | None]] = {}
    matrix = None
    if ens is not None:
        matrix = scenarios.evaluate(ens, [(i, d.start_epoch, d.end_epoch, d.features) for i, d in enumerate(pool)],
                                    limits, preferred, goal.activity)
        for i, d in enumerate(pool):
            cs = matrix.candidates[i]
            feas[i] = cs.feasible
            d.display["risk"] = {**cs.summary, "p_feasible": cs.summary.get("feasibility_fraction"), "members": ens.size}
    lam, beta = risk.profile_params(profile)

    # Stability: keep the accepted parent's future sessions unless something is clearly better
    keep: dict[tuple[int, int], float] = {}
    if parent is not None and parent.status == "accepted":
        for s in parent.sessions:
            hours = (s.candidate.start_epoch - now.timestamp()) / 3600
            if hours > 0:
                keep[(s.candidate.start_epoch, s.candidate.end_epoch)] = risk.stability_bonus(hours, beta)

    # Optimization (+ greedy baseline for comparison)
    rules = rules_for(goal)
    opt_score = {}
    for i, d in enumerate(pool):
        p_ok = (d.display.get("risk") or {}).get("p_feasible")
        opt_score[i] = risk.profile_score(profile, score_of[id(d)], d.display.get("utility"),
                                          float(d.features.get("days_ahead", 0)), settings.planning_horizon_days, p_ok)
    opt = [
        optimizer.OptCandidate(i, d.start_epoch, d.end_epoch, d.display["local_date"], min(max(opt_score[i], 0.0), 1.0),
                               d.forced, d.busy_start, d.busy_end, d.eligible)
        for i, d in enumerate(pool)
    ]
    bonus = {i: keep[(d.start_epoch, d.end_epoch)] for i, d in enumerate(pool) if (d.start_epoch, d.end_epoch) in keep}
    scenario = None
    if ens is not None and lam > 0:
        scenario = optimizer.ScenarioModel(matrix.feasible_matrix(), ens.size, settings.cvar_alpha, lam,
                                           utilities=matrix.utility_matrix())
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
    forecast_days = [date.fromisoformat(d["date"]) for d in forecast["days"]]
    days = forecast_days + [date.fromisoformat(d.display["local_date"]) for d in drafts]
    plan = Plan(
        user_id=user.id,
        location_id=location.id,
        goal_id=goal.id,
        range_start=min(days),
        range_end=max(days),
        status=status,
        version=version,
        parent_plan_id=parent.id if parent else None,
        model_version_id=ranker.model_version_id,
        ranker_name=ranker.name,
        forecast_snapshot_id=snapshot.id,
        ensemble_snapshot_id=ens.snapshot_id if ens is not None else None,
        profile=profile,
    )
    db.add(plan)
    db.flush()

    rows: dict[int, Candidate] = {}
    for d in drafts:
        row = Candidate(
            plan_id=plan.id,
            start_epoch=d.start_epoch,
            end_epoch=d.end_epoch,
            features=d.features,
            display=d.display,
            eligible=d.eligible,
            violations=d.violations,
            score=score_of.get(id(d)),
            rank=rank_of.get(id(d)),
        )
        plan.candidates.append(row)
        rows[id(d)] = row
    db.flush()
    rows_by_draft = {k: v.id for k, v in rows.items()}

    selected = sorted((rows[i] for i in chosen), key=lambda c: c.start_epoch)
    locked_windows = {(d.start_epoch, d.end_epoch) for d in drafts if d.forced and d.display is not None}
    dropped = {(pool[k].start_epoch, pool[k].end_epoch) for k in result.dropped_locked}
    sessions = []
    for c in selected:
        others = [o for o in selected if o is not c]
        s = PlannedSession(
            candidate=c,
            locked=(c.start_epoch, c.end_epoch) in locked_windows and (c.start_epoch, c.end_epoch) not in dropped,
            alternative_ids=alternatives_for(c, others, plan.candidates, goal),
        )
        plan.sessions.append(s)
        sessions.append(s)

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
            "candidates": len(drafts),
            "eligible": sum(1 for d in drafts if d.eligible),
            "feature_schema_version": cand.FEATURE_SCHEMA_VERSION,
            "ranker": ranker.name,
            "profile": profile,
            "radar": getattr(snapshot, "radar_info", None),
            "risk": result.risk,
            "risk_model": f"ensemble {ens.model} ({ens.size} members), CVaR α={settings.cvar_alpha}, λ={lam}" if scenario else
                          ("ensemble available, risk weight 0 for this profile" if ens is not None else "unavailable: deterministic forecast only"),
            "stability": {"weight": beta, "sessions_with_bonus": len(bonus)},
            "bandit": {"seed": seed, "exploration": getattr(ranker, "exploration", 0.0),
                       "safe_margin": getattr(ranker, "safe_margin", None)} if isinstance(ranker, prefs.BayesianRanker) else None,
        },
    ))

    plan.notes = _notes(result, drafts, selected, goal, rules, forecast, forecast_days, settings.planning_horizon_days) or None
    explain_plan_sessions(plan, sessions)
    db.flush()
    past = {(s.candidate.start_epoch, s.candidate.end_epoch): s.outcome for s in parent.sessions} if parent is not None else {}
    for s in sessions:
        if s.candidate.start_epoch <= now.timestamp() and (s.candidate.start_epoch, s.candidate.end_epoch) in past:
            s.outcome = past[(s.candidate.start_epoch, s.candidate.end_epoch)]
    if ens is not None:
        feas_by_cid = {cid: feas[i] for i, d in enumerate(pool) if (cid := rows_by_draft.get(id(d))) is not None}
        rep_ = risk.report(feas_by_cid, [s.candidate.id for s in sessions], goal.sessions_per_week, ens, settings.cvar_alpha)
        db.add(RiskEvaluation(plan_id=plan.id, method=rep_["method"], ensemble_snapshot_id=ens.snapshot_id,
                              alpha=settings.cvar_alpha, members=ens.size, expected_shortfall=rep_.get("expected_shortfall"),
                              cvar=rep_.get("cvar"), p_goal_met=rep_.get("p_goal_met"),
                              details={k: v for k, v in rep_.items() if k != "sessions"}))
    prefs.log_impressions(db, plan, seed if isinstance(ranker, prefs.BayesianRanker) else None,
                          getattr(ranker, "exploration", None))
    db.commit()
    return plan


def _notes(result, drafts, selected, goal, rules, forecast, forecast_days, horizon) -> str:
    notes: list[str] = []
    if forecast.get("stale"):
        notes.append("The weather provider could not be reached, so this plan uses the last saved forecast.")
    notes.extend(result.reasons)
    if result.shortfall:
        eligible = [d for d in drafts if d.eligible]
        days = len({d.display["local_date"] for d in eligible})
        reason = f"{len(eligible)} of {len(drafts)} windows in the next {horizon} days fit your availability, daylight and weather limits"
        if rules.max_per_day is not None:
            reason += f", spread over {days} day(s), with at most {rules.max_per_day} per day"
        notes.append(
            f"Scheduled {len(selected)} of {goal.sessions_per_week}: {reason}. "
            "Widen your planning hours, reduce buffers or loosen your limits to fit more."
        )
    tentative = sum(1 for c in selected if c.display.get("provisional"))
    if tentative:
        notes.append(
            f"The weather forecast covers {len(forecast_days)} days, so {tentative} "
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


def usable_candidate(db: Session, plan: Plan, candidate_id: int, others: list[Candidate]) -> Candidate:
    """A window a session may move to: in this plan, eligible, not started, no clash."""
    c = db.get(Candidate, candidate_id)
    if c is None or c.plan_id != plan.id:
        raise PlanEditError("That time isn't part of this plan", 404)
    if c.start_epoch <= datetime.now(timezone.utc).timestamp():
        raise PlanEditError("That time has already started. Pick a later one.")
    if not compatible(c, others, plan.goal):
        rule = " or breaks the per-day limit" if rules_for(plan.goal).max_per_day else ""
        raise PlanEditError(f"That time overlaps another session (including buffers and recovery){rule}.")
    return c


def refresh_alternatives(plan: Plan) -> None:
    chosen = [s.candidate for s in plan.sessions]
    for s in plan.sessions:
        rest = [c for c in chosen if c is not s.candidate]
        s.alternative_ids = alternatives_for(s.candidate, rest, plan.candidates, plan.goal)


def move_session(db: Session, plan: Plan, session: PlannedSession, candidate_id: int, source: str = "user") -> None:
    """Move a session to another window; the user's pick is locked so refreshes keep it."""
    ensure_editable(plan)
    others = [s.candidate for s in plan.sessions if s.id != session.id]
    old = session.candidate
    session.candidate = usable_candidate(db, plan, candidate_id, others)
    session.locked = True
    refresh_alternatives(plan)
    explain_plan_sessions(plan, [session])
    prefs.record_interaction(db, plan, "moved", session_id=session.id, candidate=session.candidate,
                             moved_from=old, source=source)
    prefs.log_impressions(db, plan)


def add_session(db: Session, plan: Plan, candidate_id: int, source: str = "user") -> PlannedSession:
    ensure_editable(plan)
    others = [s.candidate for s in plan.sessions]
    if any(c.id == candidate_id for c in others):
        raise PlanEditError("That time is already in your plan")
    session = PlannedSession(candidate=usable_candidate(db, plan, candidate_id, others), locked=True)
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
    rules = rules_for(plan.goal)
    sessions = sorted(plan.sessions, key=lambda s: s.candidate.start_epoch)
    selected = [to_opt(s.candidate) for s in sessions]
    labels = {s.candidate.id: f"run {i + 1} ({explain.when(s.candidate.display)})" for i, s in enumerate(sessions)}
    chosen_ids = {s.candidate_id for s in sessions}
    worst_rank = max((s.candidate.rank or 0 for s in sessions), default=0)

    not_chosen = []
    for c in sorted((c for c in plan.candidates if c.rank and c.id not in chosen_ids), key=lambda c: c.rank):
        if c.rank > worst_rank or len(not_chosen) >= limit:
            break
        if c.start_epoch <= datetime.now(timezone.utc).timestamp():
            continue
        not_chosen.append({
            "candidate_id": c.id,
            "when": explain.when(c.display),
            "rank": c.rank,
            "score": c.score,
            "reason": explain.why_not_selected(to_opt(c), selected, rules, labels),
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
    db.execute(
        update(Plan)
        .where(
            Plan.user_id == plan.user_id,
            Plan.goal_id == plan.goal_id,
            Plan.id != plan.id,
            Plan.status.in_(("draft", "proposed", "accepted")),
        )
        .values(status="superseded")
    )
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
    new_at = {(c.start_epoch, c.end_epoch): c for c in new.candidates}
    old_sessions = sorted(old.sessions, key=lambda s: s.candidate.start_epoch)
    new_sessions = sorted(new.sessions, key=lambda s: s.candidate.start_epoch)
    key = lambda s: (s.candidate.start_epoch, s.candidate.end_epoch)  # noqa: E731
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
                          profile=plan.profile or "balanced", allow_lock_repair=allow_lock_repair)
    proposed.changes = diff_plans(plan, proposed)
    db.commit()
    return proposed
