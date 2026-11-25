"""Proposed changes. Nothing is modified until the user confirms, and confirmation re-validates.

Session moves are chosen deterministically from the plan's own candidates (no LLM numbers) and
pass through the same constraint checks as manual edits (`planner.move_session`).
"""

import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import AssistantProposal, Candidate, Goal, Location, Plan, PlannedSession, Preference, User
from ...schemas import GoalPatch, PreferredConditions, WeatherLimits
from .. import explain, planner
from .schemas import GOAL_FIELDS, LIMIT_FIELDS, PREFERENCE_FIELDS, ChangeRequest

PROPOSAL_TTL_SECONDS = 3600
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class ProposalError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


def current_plan(db: Session, user: User, plan_id: int | None = None) -> Plan:
    if plan_id is not None:
        plan = db.get(Plan, plan_id)
        if plan is None or plan.user_id != user.id:
            raise ProposalError("Plan not found", 404)
        return plan
    for status in ("accepted", "proposed", "draft"):
        plan = db.scalar(select(Plan).where(Plan.user_id == user.id, Plan.status == status).order_by(Plan.id.desc()).limit(1))
        if plan:
            return plan
    raise ProposalError("You don't have a plan yet. Generate one first.", 404)


def _find_session(plan: Plan, req: ChangeRequest) -> PlannedSession:
    tz = ZoneInfo(plan.location.timezone)
    if req.session_id is not None:
        for s in plan.sessions:
            if s.id == req.session_id:
                return s
        raise ProposalError("That session isn't in this plan", 404)
    if req.session_weekday:
        matches = [s for s in plan.sessions
                   if WEEKDAYS[datetime.fromtimestamp(s.candidate.start_epoch, tz).weekday()] == req.session_weekday]
        if len(matches) == 1:
            return matches[0]
        raise ProposalError(f"Found {len(matches)} sessions on {req.session_weekday.capitalize()}; say which one.", 409)
    raise ProposalError("Say which session to change (session_id or weekday).", 422)


def _rain(c: Candidate) -> float:
    return max(c.features["rain_chance_max"], c.features["snow_chance_max"])


def choose_window(plan: Plan, session: PlannedSession, req: ChangeRequest, db: Session) -> Candidate:
    """Deterministic target selection for a move, from the plan's existing candidates."""
    now = time.time()
    current = session.candidate
    others = [s.candidate for s in plan.sessions if s.id != session.id]
    if req.criterion == "specific":
        if req.candidate_id is None:
            raise ProposalError("candidate_id is required for a specific time", 422)
        return planner.usable_candidate(db, plan, req.candidate_id, others)
    pool = [
        c for c in plan.candidates
        if c.eligible and c.id != current.id and c.start_epoch > now and planner.compatible(c, others, plan)
        and (not req.same_day or c.display["local_date"] == current.display["local_date"])
    ]
    if req.criterion in ("warmer", "drier", "calmer"):
        pool = [c for c in pool if not c.display.get("provisional")]  # no forecast → can't compare weather
    f = current.features
    if req.criterion == "warmer":
        pool = [c for c in pool if c.features["feelslike_mean_c"] > f["feelslike_mean_c"]]
        key = lambda c: (-c.features["feelslike_mean_c"], -(c.score or 0))  # noqa: E731
    elif req.criterion == "drier":
        pool = [c for c in pool if _rain(c) < _rain(current)]
        key = lambda c: (_rain(c), -(c.score or 0))  # noqa: E731
    elif req.criterion == "calmer":
        pool = [c for c in pool if c.features["wind_kph_max"] < f["wind_kph_max"]]
        key = lambda c: (c.features["wind_kph_max"], -(c.score or 0))  # noqa: E731
    elif req.criterion == "earlier":
        pool = [c for c in pool if c.start_epoch < current.start_epoch]
        key = lambda c: (current.start_epoch - c.start_epoch, -(c.score or 0))  # noqa: E731
    elif req.criterion == "later":
        pool = [c for c in pool if c.start_epoch > current.start_epoch]
        key = lambda c: (c.start_epoch - current.start_epoch, -(c.score or 0))  # noqa: E731
    else:  # best
        pool = [c for c in pool if (c.score or 0) > (current.score or 0)]
        key = lambda c: -(c.score or 0)  # noqa: E731
    if not pool:
        where = " on the same day" if req.same_day else ""
        raise ProposalError(f"No {req.criterion} time fits your availability, limits and other sessions{where}.", 409)
    return sorted(pool, key=key)[0]


def _window(c: Candidate) -> dict[str, Any]:
    f = c.features
    out = {"candidate_id": c.id, "when": explain.when(c.display), "tentative": bool(c.display.get("provisional")),
           "score": c.score}
    if not c.display.get("provisional"):
        out.update(feels_like_c=f["feelslike_mean_c"], rain_chance_pct=f["rain_chance_max"], wind_kph=f["wind_kph_max"])
    return out


def _location_for(db: Session, user: User, plan: Plan | None) -> Location:
    if plan is not None:
        return plan.location
    loc = db.scalar(select(Location).where(Location.user_id == user.id).order_by(Location.id).limit(1))
    if loc is None:
        raise ProposalError("Add a location first.", 404)
    return loc


def propose(db: Session, user: User, req: ChangeRequest, source: str = "assistant") -> AssistantProposal:
    payload: dict[str, Any] = {"kind": req.kind}
    if req.kind in ("move_session", "add_session", "remove_session"):
        plan = current_plan(db, user, req.plan_id)
        planner.ensure_editable(plan)
        payload["plan_id"] = plan.id
        if req.kind == "move_session":
            session = _find_session(plan, req)
            target = choose_window(plan, session, req, db)
            payload.update(session_id=session.id, candidate_id=target.id, before=_window(session.candidate), after=_window(target))
            summary = f"Move {payload['before']['when']} to {payload['after']['when']}."
        elif req.kind == "add_session":
            if req.candidate_id is None:
                raise ProposalError("candidate_id is required to add a session", 422)
            target = planner.usable_candidate(db, plan, req.candidate_id, [s.candidate for s in plan.sessions])
            payload.update(candidate_id=target.id, after=_window(target))
            summary = f"Add a session at {payload['after']['when']}."
        else:
            session = _find_session(plan, req)
            payload.update(session_id=session.id, before=_window(session.candidate))
            summary = f"Remove the {payload['before']['when']} session."
    elif req.kind == "update_preferences":
        changes = {k: v for k, v in req.model_dump().items() if k in PREFERENCE_FIELDS and v is not None}
        if not changes:
            raise ProposalError("No preference changes were given.", 422)
        plan = None
        try:
            plan = current_plan(db, user)
        except ProposalError:
            pass
        loc = _location_for(db, user, plan)
        limits, preferred = planner.load_preferences(db, user, loc)
        new_limits = WeatherLimits(**{**limits.model_dump(), **{k: v for k, v in changes.items() if k in LIMIT_FIELDS}})
        new_pref = PreferredConditions(**{**preferred.model_dump(), **{k: v for k, v in changes.items() if k not in LIMIT_FIELDS}})
        if new_pref.ideal_temp_min_c > new_pref.ideal_temp_max_c:
            raise ProposalError("The ideal temperature range would be empty.", 422)
        before = {k: (limits.model_dump() | preferred.model_dump())[k] for k in changes}
        payload.update(location_id=loc.id, changes=changes, before=before)
        summary = "Change " + ", ".join(f"{k.replace('_', ' ')} from {before[k]} to {v}" for k, v in changes.items()) + "."
    elif req.kind == "create_goal":
        from ...schemas import GoalIn
        from ..activities import info, label, normalize

        if not req.activity:
            raise ProposalError("An activity name is required.", 422)
        key = normalize(req.activity)
        d = info(key)
        body = GoalIn(activity=key, duration_minutes=req.duration_minutes or d["duration"],
                      sessions_per_week=req.sessions_per_week or d["per_week"],
                      separate_days=req.separate_days if req.separate_days is not None else d["separate_days"],
                      min_gap_minutes=req.min_gap_minutes if req.min_gap_minutes is not None else d["recovery"],
                      priority=req.priority or 2)
        existing = db.scalar(select(Goal).where(Goal.user_id == user.id, Goal.active.is_(True), Goal.activity == key))
        if existing is not None:
            raise ProposalError(f"You already have a {label(key).lower()} goal; change it instead.", 409)
        payload.update(goal=body.model_dump())
        level = {1: "low", 2: "normal", 3: "high"}[body.priority]
        summary = f"Add {label(key).lower()}: {body.sessions_per_week}× {body.duration_minutes} min per week, {level} priority."
    else:  # update_goal
        changes = {k: v for k, v in req.model_dump().items() if k in GOAL_FIELDS and v is not None}
        if not changes:
            raise ProposalError("No goal changes were given.", 422)
        GoalPatch(**changes)  # validation
        q = select(Goal).where(Goal.user_id == user.id, Goal.active.is_(True))
        goal = None
        if req.goal_id is not None:
            goal = db.scalar(q.where(Goal.id == req.goal_id))
        elif req.activity:
            from ..activities import normalize

            goal = db.scalar(q.where(Goal.activity == normalize(req.activity)))
        goal = goal or db.scalar(q.order_by(Goal.id).limit(1))
        if goal is None:
            raise ProposalError("No active goal.", 404)
        before = {k: getattr(goal, k) for k in changes}
        payload.update(goal_id=goal.id, changes=changes, before=before)
        summary = "Change goal " + ", ".join(f"{k.replace('_', ' ')} from {before[k]} to {v}" for k, v in changes.items()) + "."
    proposal = AssistantProposal(user_id=user.id, kind=req.kind, payload=payload, summary=summary, source=source,
                                 expires_at=int(time.time()) + PROPOSAL_TTL_SECONDS)
    db.add(proposal)
    db.commit()
    return proposal


def apply(db: Session, user: User, proposal: AssistantProposal) -> AssistantProposal:
    """Apply a confirmed proposal. Every constraint is checked again against current data."""
    if proposal.user_id != user.id:
        raise ProposalError("Proposal not found", 404)
    if proposal.status != "pending":
        raise ProposalError(f"This proposal is already {proposal.status}.")
    if proposal.expires_at < time.time():
        proposal.status = "expired"
        db.commit()
        raise ProposalError("This proposal expired. Ask again for a fresh one.")
    p = proposal.payload
    try:
        if proposal.kind in ("move_session", "add_session", "remove_session"):
            plan = current_plan(db, user, p["plan_id"])
            if proposal.kind == "move_session":
                session = db.get(PlannedSession, p["session_id"])
                if session is None or session.plan_id != plan.id:
                    raise ProposalError("That session no longer exists.")
                planner.move_session(db, plan, session, p["candidate_id"], source="assistant")
            elif proposal.kind == "add_session":
                planner.add_session(db, plan, p["candidate_id"], source="assistant")
            else:
                session = db.get(PlannedSession, p["session_id"])
                if session is None or session.plan_id != plan.id:
                    raise ProposalError("That session no longer exists.")
                planner.remove_session(db, plan, session, source="assistant")
            result = {"plan_id": plan.id}
        elif proposal.kind == "update_preferences":
            loc = db.get(Location, p["location_id"])
            limits, preferred = planner.load_preferences(db, user, loc)
            changes = p["changes"]
            new_limits = WeatherLimits(**{**limits.model_dump(), **{k: v for k, v in changes.items() if k in LIMIT_FIELDS}})
            new_pref = PreferredConditions(**{**preferred.model_dump(), **{k: v for k, v in changes.items() if k not in LIMIT_FIELDS}})
            row = db.scalar(select(Preference).where(Preference.user_id == user.id, Preference.location_id == loc.id))
            if row is None:
                row = Preference(user_id=user.id, location_id=loc.id)
                db.add(row)
            row.limits, row.preferred = new_limits.model_dump(), new_pref.model_dump()
            result = {"location_id": loc.id}
        elif proposal.kind == "create_goal":
            from ...schemas import GoalIn

            body = GoalIn(**p["goal"])
            if db.scalar(select(Goal).where(Goal.user_id == user.id, Goal.active.is_(True), Goal.activity == body.activity)):
                raise ProposalError("That activity already has a goal.")
            goal = Goal(user_id=user.id, **body.model_dump())
            db.add(goal)
            db.flush()
            result = {"goal_id": goal.id}
        else:
            goal = db.get(Goal, p["goal_id"])
            for k, v in p["changes"].items():
                setattr(goal, k, v)
            result = {"goal_id": goal.id}
    except planner.PlanEditError as exc:
        db.rollback()
        proposal.status = "failed"
        proposal.result = {"error": str(exc)}
        db.commit()
        raise ProposalError(str(exc), exc.status_code) from None
    proposal.status = "applied"
    proposal.result = result
    db.commit()
    return proposal


def as_dict(p: AssistantProposal) -> dict[str, Any]:
    return {"id": p.id, "kind": p.kind, "summary": p.summary, "status": p.status, "payload": p.payload,
            "result": p.result, "expires_at": p.expires_at, "requires_confirmation": p.status == "pending"}
