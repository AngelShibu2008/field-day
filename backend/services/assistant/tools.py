"""Function-calling tools. Each validates its arguments with Pydantic and calls a real service.

Tools never return calendar event titles, descriptions or attendees (only busy intervals).
Capabilities that aren't implemented yet (radar nowcasts, CVaR risk, multi-objective
alternatives) return `{"available": false, "reason": ...}` instead of fabricated data.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import AvailabilityException, AvailabilityRule, Candidate, FeedbackObservation, Goal, Location, User
from .. import alerts, explain, google_calendar, planner, weather
from . import proposals
from .llm import schema_for
from .schemas import ChangeRequest


@dataclass
class ToolContext:
    db: Session
    user: User
    created_proposals: list[int]


@dataclass
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    handler: Callable[[ToolContext, Any], dict[str, Any]]

    def declaration(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "parameters": schema_for(self.args)}


REGISTRY: dict[str, Tool] = {}


def tool(name: str, description: str, args: type[BaseModel]):
    def register(fn):
        REGISTRY[name] = Tool(name, description, args, fn)
        return fn
    return register


def run(ctx: ToolContext, name: str, raw_args: dict[str, Any]) -> dict[str, Any]:
    """Validate arguments, run the tool, and turn every failure into a structured error."""
    t = REGISTRY.get(name)
    if t is None:
        return {"error": f"unknown tool {name}"}
    try:
        args = t.args.model_validate(raw_args or {})
    except ValidationError as exc:
        return {"error": "invalid arguments", "details": [e["msg"] for e in exc.errors()][:5]}
    try:
        return t.handler(ctx, args)
    except (proposals.ProposalError, planner.PlanEditError, weather.WeatherError, google_calendar.CalendarError) as exc:
        return {"error": str(exc)}


# ── Helpers ────────────────────────────────────────────────────────────────


def _location(ctx: ToolContext, location_id: int | None) -> Location:
    q = select(Location).where(Location.user_id == ctx.user.id)
    q = q.where(Location.id == location_id) if location_id else q.order_by(Location.id)
    loc = ctx.db.scalar(q.limit(1))
    if loc is None:
        raise proposals.ProposalError("No saved location. Add one first.", 404)
    return loc


def _goal(ctx: ToolContext, goal_id: int | None) -> Goal:
    q = select(Goal).where(Goal.user_id == ctx.user.id, Goal.active.is_(True))
    q = q.where(Goal.id == goal_id) if goal_id else q.order_by(Goal.id)
    goal = ctx.db.scalar(q.limit(1))
    if goal is None:
        raise proposals.ProposalError("No active exercise goal. Create one first.", 404)
    return goal


def _session_summary(s: Any) -> dict[str, Any]:
    c = s.candidate
    out = {"session_id": s.id, "candidate_id": c.id, "when": explain.when(c.display), "locked": s.locked,
           "tentative": bool(c.display.get("provisional")), "score": c.score, "rank": c.rank}
    if not c.display.get("provisional"):
        f = c.features
        out.update(condition=c.display.get("condition_text"), feels_like_c=f["feelslike_mean_c"],
                   rain_chance_pct=f["rain_chance_max"], wind_kph=f["wind_kph_max"])
    return out


def _plan_summary(plan: Any) -> dict[str, Any]:
    return {
        "plan_id": plan.id, "status": plan.status, "location": plan.location.name,
        "goal": f"{plan.goal.sessions_per_week} × {plan.goal.duration_minutes} min {plan.goal.activity}",
        "sessions": [_session_summary(s) for s in sorted(plan.sessions, key=lambda s: s.candidate.start_epoch)],
        "notes": plan.notes,
    }


# ── Argument models ────────────────────────────────────────────────────────


class LocationArgs(BaseModel):
    location_id: int | None = Field(None, description="Defaults to the user's first saved location")


class ForecastArgs(LocationArgs):
    date: str | None = Field(None, description="Local date YYYY-MM-DD; defaults to the next 24 hours")


class GoalArgs(BaseModel):
    location_id: int | None = None
    goal_id: int | None = None


class RankArgs(GoalArgs):
    limit: int = Field(8, ge=1, le=25)
    date: str | None = Field(None, description="Only windows on this local date (YYYY-MM-DD)")


class PlanArgs(BaseModel):
    plan_id: int | None = Field(None, description="Defaults to the accepted plan, else the newest draft")


class ExplainArgs(PlanArgs):
    candidate_id: int | None = Field(None, description="Explain one window instead of the whole plan")


class AvailabilityArgs(BaseModel):
    days: int = Field(7, ge=1, le=14)


class NoArgs(BaseModel):
    pass


class FeedbackArgs(BaseModel):
    session_id: int | None = None
    rating: int = Field(ge=0, le=4, description="0 = bad … 4 = great, as the user said it")
    user_words: str = Field(description="The user's own words, verbatim")
    factor: Literal["timing", "wind", "rain", "snow", "cold", "heat", "duration", "other"] | None = None


# ── Tools ──────────────────────────────────────────────────────────────────


@tool("get_weather_forecast", "Hourly forecast for a saved location (real WeatherAPI data).", ForecastArgs)
def get_weather_forecast(ctx: ToolContext, a: ForecastArgs) -> dict[str, Any]:
    loc = _location(ctx, a.location_id)
    snap = weather.get_forecast(ctx.db, loc)
    now = datetime.now(timezone.utc).timestamp()
    hours = [h for d in snap.values["days"] for h in d["hours"]
             if (h["time"].startswith(a.date) if a.date else now - 3600 < h["time_epoch"] < now + 86400)]
    return {
        "location": loc.name, "timezone": loc.timezone, "forecast_days": [d["date"] for d in snap.values["days"]],
        "stale": bool(snap.values.get("stale")), "issued_at": snap.values.get("issued_at"),
        "hours": [{"time": h["time"], "condition": h["condition_text"], "temp_c": h["temp_c"], "feels_like_c": h["feelslike_c"],
                   "rain_chance_pct": h["chance_of_rain"], "snow_chance_pct": h["chance_of_snow"], "precip_mm": h.get("precip_mm"),
                   "wind_kph": h["wind_kph"], "gust_kph": h.get("gust_kph")} for h in hours[::2]][:24],
        "note": "Every second hour shown." if len(hours) > 1 else None,
    }


@tool("get_radar_nowcast", "Short-term radar precipitation nowcast for a location.", LocationArgs)
def get_radar_nowcast(ctx: ToolContext, a: LocationArgs) -> dict[str, Any]:
    _location(ctx, a.location_id)
    return {"available": False, "reason": "Radar nowcasting (NOAA MRMS) is not implemented yet (Phase 2). "
            "Use get_weather_forecast for hourly precipitation probability instead."}


@tool("get_weather_alerts", "Active NOAA NWS weather alerts for a US location.", LocationArgs)
def get_weather_alerts(ctx: ToolContext, a: LocationArgs) -> dict[str, Any]:
    loc = _location(ctx, a.location_id)
    return alerts.active_alerts(loc.lat, loc.lon)


@tool("get_user_preferences", "The user's hard weather limits and soft preferences.", LocationArgs)
def get_user_preferences(ctx: ToolContext, a: LocationArgs) -> dict[str, Any]:
    loc = _location(ctx, a.location_id)
    limits, preferred = planner.load_preferences(ctx.db, ctx.user, loc)
    return {"location": loc.name, "hard_limits": limits.model_dump(), "soft_preferences": preferred.model_dump()}


@tool("get_calendar_availability", "Manual availability, blocked commitments and Google Calendar busy times (times only).", AvailabilityArgs)
def get_calendar_availability(ctx: ToolContext, a: AvailabilityArgs) -> dict[str, Any]:
    db, user = ctx.db, ctx.user
    tz = ZoneInfo(user.timezone or "UTC")
    rules = db.scalars(select(AvailabilityRule).where(AvailabilityRule.user_id == user.id)).all()
    today = datetime.now(tz).date()
    exceptions = db.scalars(select(AvailabilityException).where(
        AvailabilityException.user_id == user.id, AvailabilityException.date >= today,
        AvailabilityException.date <= today + timedelta(days=a.days))).all()
    now = int(datetime.now(timezone.utc).timestamp())
    busy = google_calendar.busy_intervals(db, user.id, now, now + a.days * 86400)
    conn = google_calendar.get_connection(db, user)
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    return {
        "weekly_availability": [f"{days[r.weekday]} {r.start_local}–{r.end_local}" for r in rules],
        "commitments": [{"date": str(e.date), "from": e.start_local, "to": e.end_local, "kind": e.kind} for e in exceptions],
        "google_calendar": "connected" if conn else "not connected",
        "calendar_busy": [{"from": datetime.fromtimestamp(s, tz).isoformat(), "to": datetime.fromtimestamp(e, tz).isoformat()} for s, e in busy][:40],
    }


@tool("get_exercise_goals", "The user's active exercise goals.", NoArgs)
def get_exercise_goals(ctx: ToolContext, a: NoArgs) -> dict[str, Any]:
    goals = ctx.db.scalars(select(Goal).where(Goal.user_id == ctx.user.id, Goal.active.is_(True))).all()
    return {"goals": [{"goal_id": g.id, "activity": g.activity, "duration_minutes": g.duration_minutes,
                       "sessions_per_week": g.sessions_per_week, "separate_days": g.separate_days,
                       "recovery_minutes": g.min_gap_minutes, "prep_minutes": g.prep_minutes or 0,
                       "travel_minutes": g.travel_minutes or 0} for g in goals]}


def _preview(ctx: ToolContext, a: GoalArgs, limit: int, date: str | None, ranked: bool) -> dict[str, Any]:
    loc, goal = _location(ctx, a.location_id), _goal(ctx, a.goal_id)
    snap, drafts, preferred, _ = planner.build_candidates(ctx.db, ctx.user, loc, goal)
    ranker, scores = planner.score_drafts(ctx.db, drafts, preferred, goal.activity, ctx.user)
    items = [d for d in drafts if d.eligible and (not date or d.display["local_date"] == date)]
    if ranked:
        items.sort(key=lambda d: -scores.get(id(d), 0))
    out = []
    for d in items[:limit]:
        u = d.display["utility"]
        out.append({"when": explain.when(d.display), "tentative": bool(d.display.get("provisional")),
                    "score": round(scores.get(id(d), 0), 3),
                    "top_factors": [f"{c['label']} +{c['contribution']:.2f}" for c in explain.top_factors(u)]})
    return {"ranker": ranker.name, "total_windows": len(drafts), "eligible_windows": sum(d.eligible for d in drafts),
            "ineligible_reasons_sample": sorted({v for d in drafts for v in d.violations})[:6], "windows": out}


@tool("generate_candidates", "Every exercise window that fits availability, daylight and hard weather limits.", RankArgs)
def generate_candidates(ctx: ToolContext, a: RankArgs) -> dict[str, Any]:
    return _preview(ctx, a, a.limit, a.date, ranked=False)


@tool("rank_candidates", "Windows ordered by the deterministic utility score, with the factors behind each score.", RankArgs)
def rank_candidates(ctx: ToolContext, a: RankArgs) -> dict[str, Any]:
    return _preview(ctx, a, a.limit, a.date, ranked=True)


@tool("optimize_schedule", "Run the CP-SAT optimizer and create a new DRAFT plan (nothing is accepted).", GoalArgs)
def optimize_schedule(ctx: ToolContext, a: GoalArgs) -> dict[str, Any]:
    plan = planner.build_plan(ctx.db, ctx.user, _location(ctx, a.location_id), _goal(ctx, a.goal_id))
    run = planner.explain_plan(plan)["optimization"]
    return {**_plan_summary(plan), "solver": {k: run[k] for k in ("status", "objective", "shortfall", "runtime_ms")},
            "note": "This is a draft; the user must accept it in the app."}


@tool("evaluate_schedule_risk", "Weather risk of each session in a plan from the latest forecast.", PlanArgs)
def evaluate_schedule_risk(ctx: ToolContext, a: PlanArgs) -> dict[str, Any]:
    plan = proposals.current_plan(ctx.db, ctx.user, a.plan_id)
    rows = []
    for s in sorted(plan.sessions, key=lambda s: s.candidate.start_epoch):
        c = s.candidate
        if c.display.get("provisional"):
            rows.append({**_session_summary(s), "risk": "unknown: no forecast for this day yet"})
            continue
        rain = max(c.features["rain_chance_max"], c.features["snow_chance_max"])
        rows.append({**_session_summary(s), "max_precip_chance_pct": rain, "hard_limit_violations": c.violations})
    return {"method": "deterministic forecast check (max precipitation probability over the session)",
            "probabilistic_risk": {"available": False, "reason": "Ensemble scenarios and CVaR are not implemented yet (Phase 3)."},
            "forecast_retrieved_at": str(plan.snapshot.retrieved_at), "sessions": rows}


@tool("generate_alternative_schedules", "Alternative times for each session of a plan.", PlanArgs)
def generate_alternative_schedules(ctx: ToolContext, a: PlanArgs) -> dict[str, Any]:
    plan = proposals.current_plan(ctx.db, ctx.user, a.plan_id)
    by_id = {c.id: c for c in plan.candidates}
    return {
        "per_session_alternatives": [
            {"session": explain.when(s.candidate.display), "session_id": s.id,
             "alternatives": [{"candidate_id": by_id[x].id, "when": explain.when(by_id[x].display), "score": by_id[x].score}
                              for x in s.alternative_ids if x in by_id]}
            for s in sorted(plan.sessions, key=lambda s: s.candidate.start_epoch)
        ],
        "whole_schedule_alternatives": {"available": False, "reason": "Balanced/weather-first/convenience-first schedules arrive in Phase 3."},
    }


@tool("explain_recommendation", "Why sessions were chosen and why higher-ranked windows were not.", ExplainArgs)
def explain_recommendation(ctx: ToolContext, a: ExplainArgs) -> dict[str, Any]:
    if a.candidate_id:
        c = ctx.db.get(Candidate, a.candidate_id)
        if c is None or c.plan.user_id != ctx.user.id:
            return {"error": "Candidate not found"}
        return {"when": explain.when(c.display), "eligible": c.eligible, "violations": c.violations,
                "score": c.score, "rank": c.rank, "utility": c.display.get("utility"),
                "selected": any(s.candidate_id == c.id for s in c.plan.sessions)}
    ex = planner.explain_plan(proposals.current_plan(ctx.db, ctx.user, a.plan_id))
    for s in ex["sessions"]:
        s.pop("utility", None)
        s.pop("start", None)
    return ex


@tool("propose_schedule_change",
      "Propose moving/adding/removing a session or changing preferences/goal. Returns a proposal the user must confirm; "
      "it does NOT change anything. Targets are chosen by the backend from the plan's real windows.", ChangeRequest)
def propose_schedule_change(ctx: ToolContext, a: ChangeRequest) -> dict[str, Any]:
    p = proposals.propose(ctx.db, ctx.user, a)
    ctx.created_proposals.append(p.id)
    return proposals.as_dict(p)


@tool("record_user_feedback", "Store the user's feedback about a session as a PROPOSED observation for them to confirm.", FeedbackArgs)
def record_user_feedback(ctx: ToolContext, a: FeedbackArgs) -> dict[str, Any]:
    candidate_id = None
    if a.session_id:
        plan = proposals.current_plan(ctx.db, ctx.user)
        match = [s for s in plan.sessions if s.id == a.session_id]
        candidate_id = match[0].candidate_id if match else None
    obs = FeedbackObservation(user_id=ctx.user.id, session_id=a.session_id, candidate_id=candidate_id, source="assistant-tool",
                              text=a.user_words[:1000], structured={"rating": a.rating, "factor": a.factor}, status="proposed")
    ctx.db.add(obs)
    ctx.db.commit()
    return {"observation_id": obs.id, "status": "proposed", "note": "The user confirms it in the app before it is used."}


def declarations() -> list[dict[str, Any]]:
    return [t.declaration() for t in REGISTRY.values()]


def tool_names() -> list[str]:
    return list(REGISTRY)

