"""User flow steps 5–8: generate, review, accept/edit, refresh; plus feedback."""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from sqlalchemy import select

from ..deps import DB, CurrentUser, owned
from ..models import Candidate, Feedback, Goal, Location, Plan, PlannedSession
from ..schemas import CandidatesIn, FeedbackIn, GeneratePlanIn, ReplanIn, SessionCreate, SessionUpdate
from ..services import alternatives as alts
from ..services import candidates as cand
from ..services import explain, ics, planner, replan, risk
from ..services import preferences as prefs

router = APIRouter(prefix="/api")


# ── Serialization ──────────────────────────────────────────────────────────


def candidate_out(c: Candidate, tz: ZoneInfo) -> dict[str, Any]:
    f = c.features
    return {
        "id": c.id,
        "start": datetime.fromtimestamp(c.start_epoch, tz).isoformat(),
        "end": datetime.fromtimestamp(c.end_epoch, tz).isoformat(),
        "eligible": c.eligible,
        "provisional": bool(c.display.get("provisional")),
        "tentative": bool(c.display.get("provisional")),  # spec name; same meaning
        "utility": c.display.get("utility"),
        "preference": c.display.get("preference"),
        "risk": c.display.get("risk"),
        "violations": c.violations or [],
        "safety": cand.hazards_of(c),
        "score": c.score,
        "rank": c.rank,
        "goal_id": c.goal_id,
        "weather": {
            "condition_text": c.display.get("condition_text"),
            "condition_icon": c.display.get("condition_icon"),
            "temp_c": f["temp_mean_c"],
            "feelslike_c": f["feelslike_mean_c"],
            "chance_of_rain": f["rain_chance_max"],
            "chance_of_snow": f["snow_chance_max"],
            "wind_kph": f["wind_kph_max"],
        },
    }


def _goal_out(g: Goal) -> dict[str, Any]:
    from ..services.activities import label

    return {"id": g.id, "activity": g.activity, "activity_label": g.label or label(g.activity), "label": g.label,
            "duration_minutes": g.duration_minutes, "sessions_per_week": g.sessions_per_week, "priority": g.priority or 2,
            "location_id": g.location_id, "min_gap_minutes": g.min_gap_minutes or 0, "separate_days": g.separate_days,
            "max_sessions_per_day": planner.rules_for(g).max_per_day}


def _session_goal(plan: Plan, s: PlannedSession) -> dict[str, Any]:
    from ..services.activities import label

    g = planner.goal_for(plan, s.candidate)
    return {"goal_id": g.id, "activity": g.activity, "activity_label": g.label or label(g.activity)}


def plan_out(plan: Plan, include_candidates: bool = False, include_forecast: bool = True) -> dict[str, Any]:
    tz = ZoneInfo(plan.location.timezone)
    by_id = {c.id: c for c in plan.candidates}
    sessions = sorted(plan.sessions, key=lambda s: s.candidate.start_epoch)
    out: dict[str, Any] = {
        "id": plan.id,
        "status": plan.status,
        "version": plan.version,
        "parent_plan_id": plan.parent_plan_id,
        "location": {"id": plan.location.id, "name": plan.location.name, "timezone": plan.location.timezone},
        "goal": {
            "id": plan.goal.id,
            "activity": plan.goal.activity,
            "duration_minutes": plan.goal.duration_minutes,
            "sessions_per_week": plan.goal.sessions_per_week,
            "separate_days": plan.goal.separate_days,
            "min_gap_minutes": plan.goal.min_gap_minutes,
            "prep_minutes": plan.goal.prep_minutes or 0,
            "travel_minutes": plan.goal.travel_minutes or 0,
            "max_sessions_per_day": planner.rules_for(plan.goal).max_per_day,
        },
        "goals": [_goal_out(g) for g in planner.goals_of(plan)],
        "range": {"start": plan.range_start.isoformat(), "end": plan.range_end.isoformat()},
        "ranker": {"name": plan.ranker_name, "model_version_id": plan.model_version_id},
        "profile": plan.profile or "balanced",
        "risk_available": plan.ensemble_snapshot_id is not None or any("scenario_q" in (s.candidate.display or {}) for s in plan.sessions),
        "notes": plan.notes,
        "changes": plan.changes,
        "created_at": plan.created_at,
        "forecast_retrieved_at": plan.snapshot.retrieved_at,
        "sessions": [
            {
                **candidate_out(s.candidate, tz),
                "id": s.id,
                "candidate_id": s.candidate_id,
                "locked": s.locked,
                # a locked time outside the user's own limits = the user chose it anyway
                "overridden": planner.soft_violations(s.candidate) if s.locked and not s.candidate.eligible else [],
                "outcome": s.outcome,
                **_session_goal(plan, s),
                "explanation": s.explanation,
                "alternatives": [candidate_out(by_id[a], tz) for a in s.alternative_ids if a in by_id],
            }
            for s in sessions
        ],
        "stats": {
            "candidates": len(plan.candidates),
            "eligible": sum(1 for c in plan.candidates if c.eligible),
        },
    }
    if include_candidates:
        out["candidates"] = [candidate_out(c, tz) for c in plan.candidates]
    if include_forecast:
        out["forecast"] = plan.snapshot.values["days"]
    return out


def _plan(db, plan_id: int, user) -> Plan:
    return owned(db.get(Plan, plan_id), user, "Plan")


# ── Plans ──────────────────────────────────────────────────────────────────


@router.post("/plans", status_code=201)
@router.post("/plans/generate", status_code=201)
def generate_plan(body: GeneratePlanIn, user: CurrentUser, db: DB):
    location = owned(db.get(Location, body.location_id), user, "Location")
    goal = owned(db.get(Goal, body.goal_id), user, "Goal")
    goals = [goal]
    for gid in body.goal_ids or []:
        g = owned(db.get(Goal, gid), user, "Goal")
        if g.active and g.id != goal.id:
            goals.append(g)
    plan = planner.build_plan(db, user, location, goal, force_refresh=body.refresh_weather, profile=body.profile, goals=goals)
    return plan_out(plan)


@router.get("/plans")
def list_plans(user: CurrentUser, db: DB, status: str | None = None):
    query = select(Plan).where(Plan.user_id == user.id).order_by(Plan.created_at.desc()).limit(50)
    if status:
        query = query.where(Plan.status == status)
    return [plan_out(p, include_forecast=False) for p in db.scalars(query)]


@router.get("/plans/{plan_id}")
def get_plan(plan_id: int, user: CurrentUser, db: DB, include_candidates: bool = False):
    return plan_out(_plan(db, plan_id, user), include_candidates=include_candidates)


@router.post("/plans/{plan_id}/accept")
def accept_plan(plan_id: int, user: CurrentUser, db: DB):
    plan = _plan(db, plan_id, user)
    if plan.status == "superseded":
        raise HTTPException(409, "This plan was superseded by a newer version")
    return plan_out(planner.accept_plan(db, plan))


@router.post("/plans/{plan_id}/refresh", status_code=201)
def refresh_plan(plan_id: int, user: CurrentUser, db: DB, repair_locks: bool = False):
    """Re-fetch weather and return a *proposed* new version with `changes`. Accept it to apply."""
    plan = _plan(db, plan_id, user)
    if plan.status == "superseded":
        raise HTTPException(409, "Refresh the latest version of this plan instead")
    return plan_out(planner.refresh_plan(db, user, plan, allow_lock_repair=repair_locks))


def _editable_plan(db, plan_id: int, user) -> Plan:
    plan = _plan(db, plan_id, user)
    if plan.status == "superseded":
        raise HTTPException(409, "This plan was replaced by a newer version. Open your current plan.")
    return plan


def _edit(fn, *args):
    try:
        return fn(*args)
    except planner.PlanEditError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None


@router.patch("/plans/{plan_id}/sessions/{session_id}")
def update_plan_session(plan_id: int, session_id: int, body: SessionUpdate, user: CurrentUser, db: DB):
    """Spec-named alias of PATCH /sessions/{id}; the session must belong to the plan."""
    session = db.get(PlannedSession, session_id)
    if session is None or session.plan_id != plan_id:
        raise HTTPException(404, "Run not found in this plan")
    return update_session(session_id, body, user, db)


@router.patch("/sessions/{session_id}")
def update_session(session_id: int, body: SessionUpdate, user: CurrentUser, db: DB):
    """Move a run to another window and/or lock it. Works on draft, proposed and accepted plans.

    A time the user picks is locked unless `locked` says otherwise, so a later forecast
    refresh keeps it.
    """
    session = db.get(PlannedSession, session_id)
    if session is None:
        raise HTTPException(404, "Run not found")
    plan = _editable_plan(db, session.plan_id, user)
    if body.candidate_id is not None and body.candidate_id != session.candidate_id:
        _edit(planner.move_session, db, plan, session, body.candidate_id, "user", body.override)
    if body.locked is not None:
        session.locked = body.locked
        planner.explain_plan_sessions(plan, [session])
    db.commit()
    return plan_out(plan, include_forecast=False)


@router.post("/plans/{plan_id}/sessions", status_code=201)
def add_session(plan_id: int, body: SessionCreate, user: CurrentUser, db: DB):
    """Add a run at a window the user picked (locked)."""
    plan = _editable_plan(db, plan_id, user)
    _edit(planner.add_session, db, plan, body.candidate_id, "user", body.override)
    db.commit()
    return plan_out(plan, include_forecast=False)


@router.delete("/sessions/{session_id}")
def delete_session(session_id: int, user: CurrentUser, db: DB):
    """Remove a run from a plan. Returns the updated plan."""
    session = db.get(PlannedSession, session_id)
    if session is None:
        raise HTTPException(404, "Run not found")
    plan = _editable_plan(db, session.plan_id, user)
    _edit(planner.remove_session, db, plan, session)
    db.commit()
    return plan_out(plan, include_forecast=False)


# ── Explanations and export ────────────────────────────────────────────────


@router.get("/plans/{plan_id}/options")
def plan_options(plan_id: int, user: CurrentUser, db: DB, session_id: int | None = None, goal_id: int | None = None):
    """Every day of the planning horizon with every open window, for picking a time by hand.

    `session_id`: options for moving that session (same activity; it doesn't clash with itself).
    Otherwise options for adding a session (`goal_id`, or every activity in the plan).
    Each slot has a status:
      recommended – within your limits and among the day's best (Recommended view)
      ok          – within your limits
      warning     – breaks one of your own weather/daylight limits; selectable with `override`
      blocked     – not selectable: safety hazard, clashes with another session (overlap,
                    buffers, recovery, daily limit), or already in the plan
    Started windows are left out. Days without any window say why.
    """
    plan = _plan(db, plan_id, user)
    tz = ZoneInfo(plan.location.timezone)
    return _edit(planner.plan_options, plan, lambda c: candidate_out(c, tz), session_id, goal_id)


@router.get("/plans/{plan_id}/explain")
def explain_plan(plan_id: int, user: CurrentUser, db: DB):
    """Why each session was chosen, and why higher-ranked windows were not."""
    return planner.explain_plan(_plan(db, plan_id, user))


@router.get("/plans/{plan_id}/export.ics")
def export_plan(plan_id: int, user: CurrentUser, db: DB):
    plan = _plan(db, plan_id, user)
    return Response(
        content=ics.plan_to_ics(plan),
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="sunpocket-plan-{plan.id}.ics"'},
    )


@router.get("/candidates/{candidate_id}/explain")
def explain_candidate(candidate_id: int, user: CurrentUser, db: DB):
    c = db.get(Candidate, candidate_id)
    if c is None:
        raise HTTPException(404, "Candidate not found")
    plan = _plan(db, c.plan_id, user)
    eligible = sum(1 for x in plan.candidates if x.eligible)
    selected = any(s.candidate_id == c.id for s in plan.sessions)
    return {
        "candidate": candidate_out(c, ZoneInfo(plan.location.timezone)),
        "when": explain.when(c.display),
        "selected": selected,
        "features": c.features,
        "feature_schema_version": c.display.get("feature_schema_version", 1),
        "utility": c.display.get("utility"),
        "hard_constraint_violations": c.violations or [],
        "explanation": explain.session_explanation(c, locked=False, eligible_count=eligible),
    }


# ── Candidate preview (not persisted) ──────────────────────────────────────


def _preview(body: CandidatesIn, user, db, ranked: bool) -> dict[str, Any]:
    location = owned(db.get(Location, body.location_id), user, "Location")
    goal = owned(db.get(Goal, body.goal_id), user, "Goal")
    snapshot, drafts, preferred, _ = planner.build_candidates(db, user, location, goal)
    ranker, scores = planner.score_drafts(db, drafts, preferred, goal.activity, user)
    tz = ZoneInfo(location.timezone)
    items = [d for d in drafts if body.include_ineligible or d.eligible]
    if ranked:
        items.sort(key=lambda d: -scores.get(id(d), -1.0))
    out = []
    for i, d in enumerate(items[: body.limit], start=1):
        out.append({
            "rank": i if ranked else None,
            "start": datetime.fromtimestamp(d.start_epoch, tz).isoformat(),
            "end": datetime.fromtimestamp(d.end_epoch, tz).isoformat(),
            "eligible": d.eligible,
            "tentative": bool(d.display.get("provisional")),
            "violations": d.violations,
            "score": scores.get(id(d)),
            "utility": d.display.get("utility"),
            "features": d.features,
        })
    return {
        "ranker": ranker.name,
        "forecast_snapshot_id": snapshot.id,
        "forecast_stale": bool(snapshot.values.get("stale")),
        "total": len(drafts),
        "eligible": sum(1 for d in drafts if d.eligible),
        "candidates": out,
    }


@router.post("/candidates/generate")
def generate_candidates(body: CandidatesIn, user: CurrentUser, db: DB):
    """Every window in the planning horizon with features and hard-constraint results."""
    return _preview(body, user, db, ranked=False)


@router.post("/candidates/rank")
def rank_candidates(body: CandidatesIn, user: CurrentUser, db: DB):
    """Eligible windows ordered by the active ranker, with utility breakdowns."""
    return _preview(body, user, db, ranked=True)


# ── Feedback ───────────────────────────────────────────────────────────────


@router.post("/feedback", status_code=201)
def add_feedback(body: FeedbackIn, user: CurrentUser, db: DB):
    candidate = db.get(Candidate, body.candidate_id)
    if candidate is None:
        raise HTTPException(404, "Candidate not found")
    _plan(db, candidate.plan_id, user)
    row = Feedback(user_id=user.id, **body.model_dump())
    db.add(row)
    plan = db.get(Plan, candidate.plan_id)
    session = next((s for s in plan.sessions if s.candidate_id == candidate.id), None)
    prefs.record_interaction(db, plan, "rated", session_id=session.id if session else None, candidate=candidate,
                             details={"rating": body.rating})
    db.commit()
    return {"id": row.id, "candidate_id": row.candidate_id, "rating": row.rating}


# ── Risk, alternatives, what-if, replanning (Phase 3) ──────────────────────


@router.get("/plans/{plan_id}/risk")
def plan_risk(plan_id: int, user: CurrentUser, db: DB):
    """Ensemble-scenario weather risk for the plan's sessions (or `available: false`)."""
    return alts.plan_risk(db, _plan(db, plan_id, user))


@router.get("/plans/{plan_id}/alternatives")
def plan_alternatives(plan_id: int, user: CurrentUser, db: DB):
    """The same candidates re-optimized under five objective profiles."""
    return alts.alternatives(db, _plan(db, plan_id, user))


@router.post("/plans/{plan_id}/alternatives/{profile}", status_code=201)
def adopt_alternative(plan_id: int, profile: str, user: CurrentUser, db: DB):
    """Build a *proposed* new version with this profile; accept it to apply."""
    if profile not in risk.PROFILES:
        raise HTTPException(404, "Unknown profile")
    plan = _editable_plan(db, plan_id, user)
    new = planner.build_plan(db, user, plan.location, plan.goal, parent=plan, status="proposed", profile=profile,
                             goals=[g for g in planner.goals_of(plan) if g.active] or [plan.goal])
    new.changes = planner.diff_plans(plan, new)
    db.commit()
    return plan_out(new)


@router.get("/plans/{plan_id}/what-if")
def what_if(plan_id: int, candidate_id: int, user: CurrentUser, db: DB):
    """Force this window into the schedule, re-solve, and compare with the current optimum."""
    try:
        return alts.what_if(db, _plan(db, plan_id, user), candidate_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None


@router.post("/plans/{plan_id}/replan")
def replan_plan(plan_id: int, body: ReplanIn, user: CurrentUser, db: DB):
    """Rolling-horizon re-evaluation; proposes a new version only when it is worth it or a run became unsafe."""
    plan = _plan(db, plan_id, user)
    try:
        out = replan.replan(db, user, plan, trigger=body.trigger, expected_version=body.expected_version,
                            idempotency_key=body.idempotency_key, allow_lock_repair=body.repair_locks)
    except replan.ReplanConflict as exc:
        raise HTTPException(409, str(exc)) from None
    if out["proposed_plan_id"]:
        out["plan"] = plan_out(db.get(Plan, out["proposed_plan_id"]))
    return out


@router.get("/plans/{plan_id}/replanning")
def replanning_history(plan_id: int, user: CurrentUser, db: DB):
    from ..models import ReplanningEvent

    _plan(db, plan_id, user)
    rows = db.scalars(select(ReplanningEvent).where(ReplanningEvent.plan_id == plan_id).order_by(ReplanningEvent.id.desc()).limit(20))
    return [replan.event_out(r) for r in rows]


@router.get("/plans/{plan_id}/solvers")
def solver_comparison(plan_id: int, user: CurrentUser, db: DB):
    """Greedy, deterministic, lexicographic, stochastic, CVaR and stability-aware solvers on the same candidates."""
    return alts.plan_solver_comparison(db, _plan(db, plan_id, user))
