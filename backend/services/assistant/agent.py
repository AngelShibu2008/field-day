"""Assistant workflows: chat with function calling, structured extraction, guarded explanations."""

import json
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...config import get_settings
from ...models import AssistantProposal, FeedbackObservation, Goal, User
from . import guard, llm, proposals, tools
from .schemas import FEEDBACK_QUOTES, GOAL_QUOTES, PREFERENCE_QUOTES, ChangeRequest, ParsedFeedback, ParsedGoals, ParsedPreferences

SYSTEM = """You are Sunpocket's scheduling assistant for outdoor exercise.
Rules you must follow:
- Every fact about weather, availability, scores, rankings, schedules or risk must come from a tool result
  in this conversation. Never estimate, invent or round numbers into new ones. If a tool says something is
  unavailable, say so plainly.
- You don't make scheduling decisions. The optimizer and ranker do. To change anything, call
  propose_schedule_change; it only creates a proposal. Tell the user to confirm it in the app.
- The user can have several activities (running, tennis, hiking, custom ones…), each with its own goal.
  To add an activity use kind=create_goal; to change one use kind=update_goal with its activity.
- Never claim a change was made. Never ask for or mention calendar event titles or attendees.
- Times are local to the user's location. Temperatures are °C, wind is km/h.
- Be brief: two to five sentences, plain language."""


def _today_line(user: User) -> str:
    tz = ZoneInfo(user.timezone or "UTC")
    return f"Today is {datetime.now(tz):%A %Y-%m-%d}, user timezone {tz.key}."


def chat(db: Session, user: User, messages: list[dict[str, str]]) -> dict[str, Any]:
    ctx = tools.ToolContext(db, user, [])
    convo: list[dict[str, Any]] = [{"role": m["role"], "text": m["text"]} for m in messages]
    trace: list[dict[str, Any]] = []
    usage = {"prompt_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_calls": 0}
    reply_text = ""
    for _ in range(get_settings().assistant_max_tool_rounds):
        reply = llm.call(db, user, "chat", system=f"{SYSTEM}\n{_today_line(user)}", messages=convo, tools=tools.declarations())
        usage["model_calls"] += 1
        for k in ("prompt_tokens", "output_tokens", "total_tokens"):
            usage[k] += getattr(reply, k)
        if not reply.function_calls:
            reply_text = reply.text.strip()
            break
        convo.append({"role": "model", "text": reply.text, "function_calls": [c.__dict__ for c in reply.function_calls], "raw": reply.raw})
        for call in reply.function_calls:
            result = tools.run(ctx, call.name, call.args)
            trace.append({"tool": call.name, "args": call.args, "ok": "error" not in result, "error": result.get("error")})
            convo.append({"role": "tool", "name": call.name, "response": result})
    else:
        reply_text = "I couldn't finish that within the allowed number of steps. Try a more specific request."
    created = [db.get(AssistantProposal, pid) for pid in ctx.created_proposals]
    return {
        "reply": reply_text,
        "tool_calls": trace,
        "proposals": [proposals.as_dict(p) for p in created if p],
        "model": llm.get_provider().model,
        "usage": usage,
    }


# ── Structured extraction ──────────────────────────────────────────────────

PARSE_PREFS = """Extract exercise scheduling preferences from the user's message.
Only fill a field when the message states it. For each value, copy the exact supporting words from the
message into the matching *_quote field. Convert °F to °C and mph to km/h. Leave everything else null.
If something important is ambiguous, add a short question to clarifications_needed instead of guessing."""

PARSE_GOALS = """Extract the user's exercise/outdoor activity goals from their message. One entry per activity.
Use a predefined key when it fits (run, walk, cycle, hike, tennis, workout, photography), otherwise the user's
own word. Only fill a number or priority when the message states it, and copy the exact supporting words into
the matching *_quote field. If something important is unclear, add a short question to clarifications_needed."""

PARSE_FEEDBACK = """Turn the user's feedback about an exercise session into structured fields.
Only fill a field when the message states it, and copy the exact supporting words into its *_quote field."""


def _structured(db: Session, user: User, purpose: str, system: str, text: str, model_cls: Any) -> Any:
    reply = llm.call(db, user, purpose, system=system, messages=[{"role": "user", "text": text}],
                     json_schema=llm.schema_for(model_cls))
    try:
        return model_cls.model_validate_json(reply.text)
    except ValidationError as exc:
        raise llm.AssistantUnavailable(f"The model's answer didn't match the expected structure ({exc.error_count()} errors).", 502) from None


def parse_preferences(db: Session, user: User, text: str) -> dict[str, Any]:
    parsed = _structured(db, user, "parse-preferences", PARSE_PREFS, text, ParsedPreferences)
    kept, dropped = guard.check_quotes(parsed, text, PREFERENCE_QUOTES, lists=("hard_constraints", "soft_preferences"))
    goal_patch = {k: kept[k] for k in ("activity", "duration_minutes", "sessions_per_week", "separate_days", "min_gap_minutes") if k in kept}
    pref = {k: kept[k] for k in ("preferred_times", "ideal_temp_min_c", "ideal_temp_max_c", "max_rain_chance", "max_wind_kph") if k in kept}
    proposal_ids = []
    for kind, fields in (("update_goal", {k: v for k, v in goal_patch.items() if k != "activity"}), ("update_preferences", pref)):
        if not fields:
            continue
        try:
            proposal_ids.append(proposals.propose(db, user, ChangeRequest(kind=kind, **fields), source="parse").id)
        except (proposals.ProposalError, ValidationError) as exc:
            dropped.append({"field": kind, "reason": str(exc)[:200]})
    return {
        "parsed": kept,
        "dropped": dropped,
        "clarifications_needed": parsed.clarifications_needed,
        "defaults_applied": [],  # nothing is filled in silently; unspecified fields keep current settings
        "proposals": [proposals.as_dict(db.get(AssistantProposal, i)) for i in proposal_ids],
    }


def parse_goals(db: Session, user: User, text: str) -> dict[str, Any]:
    """Multi-goal intent extraction → quote-verified fields → create/update goal proposals (confirm to apply)."""
    from ..activities import normalize

    parsed = _structured(db, user, "parse-goals", PARSE_GOALS, text, ParsedGoals)
    goals_out, dropped, proposal_ids = [], [], []
    prio = {"high": 3, "normal": 2, "low": 1}
    existing = {g.activity: g for g in db.scalars(select(Goal).where(Goal.user_id == user.id, Goal.active.is_(True)))}
    for pg in parsed.goals:
        kept, drop = guard.check_quotes(pg, text, GOAL_QUOTES)
        dropped.extend({**d, "activity": pg.activity} for d in drop)
        if "activity" not in kept:
            continue
        key = normalize(kept["activity"])
        fields = {k: kept[k] for k in ("sessions_per_week", "duration_minutes") if k in kept}
        if "priority" in kept:
            fields["priority"] = prio[kept["priority"]]
        goals_out.append({"activity": key, **fields})
        try:
            if key in existing:
                if fields:
                    req = ChangeRequest(kind="update_goal", goal_id=existing[key].id, **fields)
                    proposal_ids.append(proposals.propose(db, user, req, source="parse").id)
            else:
                req = ChangeRequest(kind="create_goal", activity=key, **fields)
                proposal_ids.append(proposals.propose(db, user, req, source="parse").id)
        except (proposals.ProposalError, ValidationError) as exc:
            dropped.append({"field": key, "reason": str(exc)[:200]})
    return {"goals": goals_out, "dropped": dropped, "clarifications_needed": parsed.clarifications_needed,
            "proposals": [proposals.as_dict(db.get(AssistantProposal, i)) for i in proposal_ids]}


_WEEKDAY = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)


def parse_feedback(db: Session, user: User, text: str, session_id: int | None = None) -> dict[str, Any]:
    parsed = _structured(db, user, "parse-feedback", PARSE_FEEDBACK, text, ParsedFeedback)
    kept, dropped = guard.check_quotes(parsed, text, FEEDBACK_QUOTES)
    kept.update(category=parsed.category, sentiment=parsed.sentiment)
    # Session matching is deterministic: explicit id, else a weekday named in the user's own words.
    candidate_id = None
    try:
        plan = proposals.current_plan(db, user)
    except proposals.ProposalError:
        plan = None
    if plan is not None:
        tz = ZoneInfo(plan.location.timezone)
        if session_id is None:
            days = {d.lower() for d in _WEEKDAY.findall(text)}
            matches = [s for s in plan.sessions if f"{datetime.fromtimestamp(s.candidate.start_epoch, tz):%A}".lower() in days]
            session_id = matches[0].id if len(matches) == 1 else None
        match = [s for s in plan.sessions if s.id == session_id]
        candidate_id = match[0].candidate_id if match else None
    obs = FeedbackObservation(user_id=user.id, session_id=session_id, candidate_id=candidate_id, source="gemini-parse",
                              text=text[:1000], structured=kept, status="proposed")
    db.add(obs)
    db.commit()
    return {"observation_id": obs.id, "status": "proposed", "structured": kept, "dropped": dropped,
            "session_id": session_id, "candidate_id": candidate_id,
            "note": "Stored as a proposed observation; it isn't used for learning until you confirm it."}


# ── Explanations ───────────────────────────────────────────────────────────

EXPLAIN = """Rewrite these scheduling facts as a short, friendly explanation (at most 120 words).
Use only the facts given. Every number you write must appear in the facts. Don't add causes or weather
that aren't in the facts. Mention when a session is tentative because its forecast isn't out yet."""


def explanation_facts(db: Session, user: User, plan_id: int | None, candidate_id: int | None) -> dict[str, Any]:
    ctx = tools.ToolContext(db, user, [])
    facts = tools.run(ctx, "explain_recommendation", {"plan_id": plan_id, "candidate_id": candidate_id})
    if "error" in facts:
        raise proposals.ProposalError(facts["error"], 404)
    return facts


def deterministic_text(facts: dict[str, Any]) -> str:
    if "sessions" in facts:
        lines = [f"{s['when']}: {s['explanation']}" for s in facts["sessions"]]
        lines += [f"Not {n['when']}: {n['reason']}." for n in facts.get("higher_ranked_not_selected", [])[:3]]
        return "\n".join(lines)
    if not facts.get("eligible"):
        return f"{facts['when']} breaks your limits: " + "; ".join(facts.get("violations") or []) + "."
    return f"{facts['when']} scores {facts['score']:.2f}" + (" and is in your plan." if facts.get("selected") else ".")


def explain(db: Session, user: User, plan_id: int | None = None, candidate_id: int | None = None) -> dict[str, Any]:
    facts = explanation_facts(db, user, plan_id, candidate_id)
    fallback = deterministic_text(facts)
    if not llm.available():
        return {"text": fallback, "source": "deterministic", "facts": facts}
    try:
        reply = llm.call(db, user, "explain", system=EXPLAIN, messages=[{"role": "user", "text": json.dumps(facts, default=str)}])
    except llm.AssistantUnavailable as exc:
        return {"text": fallback, "source": "deterministic", "facts": facts, "assistant_error": str(exc)}
    bad = guard.unsupported_numbers(reply.text, facts)
    if bad:
        return {"text": fallback, "source": "deterministic", "facts": facts,
                "guard": f"Model text rejected: numbers not in the facts ({', '.join(bad[:5])})"}
    return {"text": reply.text.strip(), "source": "gemini", "facts": facts}


def propose_from_text(db: Session, user: User, text: str) -> dict[str, Any]:
    """Natural-language change request → validated ChangeRequest → proposal (not applied)."""
    request = _structured(db, user, "propose-change",
                          "Turn the user's request into a change request. Only use fields the request states; "
                          "pick criterion from the user's words (warmer, drier, calmer, earlier, later).", text, ChangeRequest)
    return proposals.as_dict(proposals.propose(db, user, request, source="parse"))

