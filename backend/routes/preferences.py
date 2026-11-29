"""Phase 4: pairwise calibration, learned preferences, interaction and completion feedback."""

from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..deps import DB, CurrentUser, owned
from ..models import Candidate, Feedback, Goal, Location, Plan, PlannedSession
from ..services import planner
from ..services import preferences as prefs

router = APIRouter(prefix="/api")


class ComparisonIn(BaseModel):
    comparison_id: int
    choice: Literal["a", "b", "skip"] = Field(description="skip = no answer; never treated as a preference")


class InteractionIn(BaseModel):
    session_id: int
    kind: Literal["viewed", "completed", "not_completed", "weather_cancelled", "calendar_cancelled"]
    note: str | None = Field(None, max_length=500)


class CompletionIn(BaseModel):
    session_id: int
    completed: bool
    reason: Literal["weather", "calendar", "other"] | None = None


class RatingIn(BaseModel):
    session_id: int | None = None
    candidate_id: int | None = None
    rating: int = Field(ge=0, le=4)
    reason: str | None = Field(None, max_length=1000)


def _defaults(db, user, location_id: int | None, goal_id: int | None) -> tuple[Location, Goal]:
    if location_id is not None:
        location = owned(db.get(Location, location_id), user, "Location")
    else:
        location = db.scalar(select(Location).where(Location.user_id == user.id).order_by(Location.id.desc()).limit(1))
    if goal_id is not None:
        goal = owned(db.get(Goal, goal_id), user, "Goal")
    else:
        goal = db.scalar(select(Goal).where(Goal.user_id == user.id, Goal.active.is_(True)).order_by(Goal.id.desc()).limit(1))
    if location is None or goal is None:
        raise HTTPException(409, "Add a location and a goal first")
    return location, goal


@router.get("/preferences/calibration")
def calibration(user: CurrentUser, db: DB, location_id: int | None = None, goal_id: int | None = None):
    """The next most informative pair of real forecast windows to compare (or `done`)."""
    location, goal = _defaults(db, user, location_id, goal_id)
    _, drafts, preferred, _ = planner.build_candidates(db, user, location, goal)
    return prefs.next_comparison(db, user.id, location, goal.activity, drafts, preferred)


@router.post("/preferences/comparison")
def answer_comparison(body: ComparisonIn, user: CurrentUser, db: DB):
    try:
        row = prefs.answer(db, user.id, body.comparison_id, body.choice)
    except LookupError:
        raise HTTPException(404, "Comparison not found") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    preferred = prefs.preferred_for(db, user.id, row.location_id)
    return {"comparison": prefs.comparison_out(row), "learned": prefs.learned_summary(db, user.id, row.activity, preferred)}


@router.get("/preferences/learned")
def learned(user: CurrentUser, db: DB, activity: str = "run", location_id: int | None = None):
    """Posterior weights with uncertainty, next to the manual prior they started from."""
    if location_id is not None:
        owned(db.get(Location, location_id), user, "Location")
    return prefs.learned_summary(db, user.id, activity, prefs.preferred_for(db, user.id, location_id))


@router.get("/preferences/comparisons")
def comparison_history(user: CurrentUser, db: DB, activity: str = "run"):
    from ..models import PreferenceComparison

    rows = db.scalars(select(PreferenceComparison).where(
        PreferenceComparison.user_id == user.id, PreferenceComparison.activity == activity,
    ).order_by(PreferenceComparison.id.desc()).limit(50))
    return [prefs.comparison_out(r) for r in rows]


@router.delete("/preferences/learned")
def reset_learned(user: CurrentUser, db: DB, activity: str = "run", confirm: bool = False):
    if not confirm:
        raise HTTPException(400, "Pass confirm=true to forget learned preferences")
    prefs.reset(db, user.id, activity)
    return {"reset": True, "activity": activity}


# ── Feedback ───────────────────────────────────────────────────────────────


def _session(db, user, session_id: int) -> tuple[PlannedSession, Plan]:
    session = db.get(PlannedSession, session_id)
    if session is None:
        raise HTTPException(404, "Run not found")
    plan = owned(db.get(Plan, session.plan_id), user, "Run")
    return session, plan


@router.post("/feedback/interaction", status_code=201)
def interaction(body: InteractionIn, user: CurrentUser, db: DB):
    session, plan = _session(db, user, body.session_id)
    ev = prefs.record_interaction(db, plan, body.kind, session_id=session.id, candidate=session.candidate,
                                  details={"note": body.note} if body.note else None)
    db.commit()
    return {"id": ev.id, "kind": ev.kind, "session_id": session.id}


@router.post("/feedback/completion", status_code=201)
def completion(body: CompletionIn, user: CurrentUser, db: DB):
    """Did the run happen? Weather and calendar cancellations are recorded separately."""
    session, plan = _session(db, user, body.session_id)
    if plan.status != "accepted":
        raise HTTPException(409, "Only runs in an accepted plan can be marked done or skipped")
    if body.completed and session.candidate.start_epoch > datetime.now(timezone.utc).timestamp():
        raise HTTPException(409, "This run hasn't started yet")
    kind = "completed" if body.completed else {"weather": "weather_cancelled", "calendar": "calendar_cancelled"}.get(body.reason or "", "not_completed")
    ev = prefs.record_interaction(db, plan, kind, session_id=session.id, candidate=session.candidate)
    session.outcome = kind
    db.commit()
    return {"id": ev.id, "kind": kind, "session_id": session.id, "reward": prefs.reward_for(kind, {})}


@router.post("/feedback/rating", status_code=201)
def rating(body: RatingIn, user: CurrentUser, db: DB):
    if body.session_id is not None:
        session, plan = _session(db, user, body.session_id)
        candidate = session.candidate
    elif body.candidate_id is not None:
        candidate = db.get(Candidate, body.candidate_id)
        if candidate is None:
            raise HTTPException(404, "Candidate not found")
        plan = owned(db.get(Plan, candidate.plan_id), user, "Candidate")
        session = None
    else:
        raise HTTPException(422, "Give session_id or candidate_id")
    db.add(Feedback(user_id=user.id, candidate_id=candidate.id, rating=body.rating, reason=body.reason))
    ev = prefs.record_interaction(db, plan, "rated", session_id=session.id if session else None, candidate=candidate,
                                  details={"rating": body.rating})
    db.commit()
    return {"id": ev.id, "candidate_id": candidate.id, "rating": body.rating}
