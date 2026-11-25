"""Gemini assistant endpoints. Read-only or proposal-only; every change needs a confirm call."""

from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select

from ..deps import DB, CurrentUser
from ..models import AssistantProposal, Candidate, Feedback, FeedbackObservation, LlmUsage, Plan
from ..services import preferences as prefs
from ..services.assistant import agent, llm, proposals
from ..services.assistant.schemas import ChangeRequest

router = APIRouter(prefix="/api/assistant")


class Message(BaseModel):
    role: Literal["user", "model"]
    text: str = Field(min_length=1, max_length=4000)


class ChatIn(BaseModel):
    messages: list[Message] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _ends_with_user(self):
        if self.messages[-1].role != "user":
            raise ValueError("The last message must be from the user")
        return self


class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class FeedbackTextIn(TextIn):
    session_id: int | None = None


class ExplainIn(BaseModel):
    plan_id: int | None = None
    candidate_id: int | None = None


class ProposeIn(BaseModel):
    request: ChangeRequest | None = None
    text: str | None = Field(None, max_length=2000)

    @model_validator(mode="after")
    def _one(self):
        if (self.request is None) == (self.text is None):
            raise ValueError("Send either a structured `request` or `text`")
        return self


def _guarded(fn, *args):
    try:
        return fn(*args)
    except proposals.ProposalError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None


@router.get("/status")
def status(user: CurrentUser):
    from ..config import get_settings

    s = get_settings()
    return {"available": llm.available(), "model": s.gemini_model if llm.available() else None,
            "rate_limit_per_minute": s.assistant_rate_limit_per_minute}


@router.post("/chat")
def chat(body: ChatIn, user: CurrentUser, db: DB):
    llm.limiter.check(user.id)
    return agent.chat(db, user, [m.model_dump() for m in body.messages])


@router.post("/parse-preferences")
def parse_preferences(body: TextIn, user: CurrentUser, db: DB):
    llm.limiter.check(user.id)
    return agent.parse_preferences(db, user, body.text)


@router.post("/parse-goals")
def parse_goals(body: TextIn, user: CurrentUser, db: DB):
    """Multi-activity goals from free text; each becomes a proposal you confirm."""
    llm.limiter.check(user.id)
    return agent.parse_goals(db, user, body.text)


@router.post("/parse-feedback")
def parse_feedback(body: FeedbackTextIn, user: CurrentUser, db: DB):
    llm.limiter.check(user.id)
    return agent.parse_feedback(db, user, body.text, body.session_id)


@router.post("/explain")
def explain(body: ExplainIn, user: CurrentUser, db: DB):
    """Works without Gemini: returns the deterministic explanation (`source: deterministic`)."""
    if llm.available():
        llm.limiter.check(user.id)
    return _guarded(agent.explain, db, user, body.plan_id, body.candidate_id)


@router.post("/propose-change", status_code=201)
def propose_change(body: ProposeIn, user: CurrentUser, db: DB):
    """Structured requests work without Gemini; `text` requests need it."""
    if body.text is not None:
        llm.limiter.check(user.id)
        return _guarded(agent.propose_from_text, db, user, body.text)
    return proposals.as_dict(_guarded(proposals.propose, db, user, body.request, "api"))


@router.get("/proposals")
def list_proposals(user: CurrentUser, db: DB, status: str = "pending"):
    rows = db.scalars(select(AssistantProposal).where(AssistantProposal.user_id == user.id, AssistantProposal.status == status)
                      .order_by(AssistantProposal.id.desc()).limit(50))
    return [proposals.as_dict(p) for p in rows]


def _proposal(db, user, proposal_id: int) -> AssistantProposal:
    p = db.get(AssistantProposal, proposal_id)
    if p is None or p.user_id != user.id:
        raise HTTPException(404, "Proposal not found")
    return p


@router.post("/proposals/{proposal_id}/confirm")
def confirm_proposal(proposal_id: int, user: CurrentUser, db: DB):
    return proposals.as_dict(_guarded(proposals.apply, db, user, _proposal(db, user, proposal_id)))


@router.post("/proposals/{proposal_id}/reject")
def reject_proposal(proposal_id: int, user: CurrentUser, db: DB):
    p = _proposal(db, user, proposal_id)
    if p.status == "pending":
        p.status = "rejected"
        db.commit()
    return proposals.as_dict(p)


@router.post("/observations/{observation_id}/{decision}")
def decide_observation(observation_id: int, decision: Literal["confirm", "reject"], user: CurrentUser, db: DB):
    """Confirmed observations with a rating and a known window also become explicit feedback rows."""
    obs = db.get(FeedbackObservation, observation_id)
    if obs is None or obs.user_id != user.id:
        raise HTTPException(404, "Observation not found")
    if obs.status != "proposed":
        raise HTTPException(409, f"Already {obs.status}")
    obs.status = "confirmed" if decision == "confirm" else "rejected"
    rating = (obs.structured or {}).get("rating")
    if obs.status == "confirmed" and rating is not None and obs.candidate_id:
        db.add(Feedback(user_id=user.id, candidate_id=obs.candidate_id, rating=int(rating), reason=obs.text[:1000]))
        cand = db.get(Candidate, obs.candidate_id)
        plan = db.get(Plan, cand.plan_id) if cand else None
        if plan is not None and plan.user_id == user.id:
            prefs.record_interaction(db, plan, "rated", session_id=obs.session_id, candidate=cand,
                                     details={"rating": int(rating), "observation_id": obs.id}, source="assistant")
    db.commit()
    return {"id": obs.id, "status": obs.status}


@router.get("/usage")
def usage(user: CurrentUser, db: DB, days: int = 30):
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.execute(
        select(LlmUsage.purpose, LlmUsage.status, func.count(), func.sum(LlmUsage.total_tokens), func.avg(LlmUsage.latency_ms))
        .where(LlmUsage.user_id == user.id, LlmUsage.created_at >= since)
        .group_by(LlmUsage.purpose, LlmUsage.status)
    ).all()
    return {"days": days, "by_purpose": [
        {"purpose": p, "status": s, "calls": n, "total_tokens": int(t or 0), "avg_latency_ms": round(a or 0, 1)} for p, s, n, t, a in rows
    ]}
