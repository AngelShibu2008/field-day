"""Unified timeline: commitments (manual + imported) and planned activities from one source."""

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query
from sqlalchemy import select

from ..deps import DB, CurrentUser
from ..models import AvailabilityException, Location, Plan
from ..services import activities, explain, planner

router = APIRouter(prefix="/api")


def _zone(db, user) -> ZoneInfo:
    loc = db.scalar(select(Location).where(Location.user_id == user.id).order_by(Location.id.desc()).limit(1))
    for name in (loc.timezone if loc else None, user.timezone, "UTC"):
        try:
            if name:
                return ZoneInfo(name)
        except Exception:
            continue
    return ZoneInfo("UTC")


def commitment_epochs(row: AvailabilityException, tz: ZoneInfo) -> tuple[int, int]:
    if row.start_epoch is not None and row.end_epoch is not None:
        return row.start_epoch, row.end_epoch
    day = row.date
    a = datetime.combine(day, datetime.strptime(row.start_local, "%H:%M").time(), tz)
    b = datetime.combine(day, datetime.strptime(row.end_local, "%H:%M").time(), tz)
    return int(a.timestamp()), int(b.timestamp())


@router.get("/timeline")
def timeline(user: CurrentUser, db: DB, days: int = Query(7, ge=1, le=31), past_hours: int = Query(12, ge=0, le=168)):
    """Everything on the user's calendar for the period: commitments and planned sessions.

    Sessions come from accepted plans and the newest draft/proposed plan (marked `suggested`).
    Times are ISO strings in the user's local zone plus UTC epochs."""
    tz = _zone(db, user)
    now = datetime.now(timezone.utc)
    t0, t1 = int((now - timedelta(hours=past_hours)).timestamp()), int((now + timedelta(days=days)).timestamp())
    iso = lambda e: datetime.fromtimestamp(e, tz).isoformat()  # noqa: E731
    items: list[dict[str, Any]] = []
    for row in db.scalars(select(AvailabilityException).where(AvailabilityException.user_id == user.id)):
        if row.kind != "blocked":
            continue
        a, b = commitment_epochs(row, tz)
        if b <= t0 or a >= t1:
            continue
        items.append({"type": "commitment", "id": f"c{row.id}", "commitment_id": row.id, "source": row.source or "manual",
                      "title": row.title or row.note or ("Busy" if (row.source or "manual") != "manual" else "Commitment"),
                      "start": iso(a), "end": iso(b), "start_epoch": a, "end_epoch": b, "all_day": bool(row.all_day),
                      "blocking": bool(row.blocking if row.blocking is not None else True), "excluded": bool(row.excluded),
                      "status_detail": row.status_detail, "calendar_id": row.calendar_id})
    plans = list(db.scalars(select(Plan).where(Plan.user_id == user.id, Plan.status.in_(("accepted", "draft", "proposed")))
                            .order_by(Plan.created_at.desc())))
    accepted = [p for p in plans if p.status == "accepted"]
    pending = next((p for p in plans if p.status != "accepted"), None)  # newest suggestion, marked `suggested`
    shown = accepted + ([pending] if pending else [])
    for plan in shown:
        for s in plan.sessions:
            c = s.candidate
            if c.end_epoch <= t0 or c.start_epoch >= t1:
                continue
            g = planner.goal_for(plan, c)
            items.append({"type": "session", "id": f"s{s.id}", "session_id": s.id, "plan_id": plan.id, "plan_status": plan.status,
                          "suggested": plan.status != "accepted", "goal_id": g.id, "activity": g.activity,
                          "title": g.label or activities.label(g.activity), "start": iso(c.start_epoch), "end": iso(c.end_epoch),
                          "start_epoch": c.start_epoch, "end_epoch": c.end_epoch, "locked": s.locked, "outcome": s.outcome,
                          "tentative": bool(c.display.get("provisional")), "when": explain.when(c.display),
                          "weather_ok_fraction": (c.display.get("risk") or {}).get("p_feasible"),
                          "condition_text": c.display.get("condition_text"), "condition_icon": c.display.get("condition_icon"),
                          "feelslike_c": c.features.get("feelslike_mean_c"), "chance_of_rain": c.features.get("rain_chance_max")})
    items.sort(key=lambda x: (x["start_epoch"], x["type"] != "commitment"))
    return {"timezone": tz.key, "from": iso(t0), "to": iso(t1), "items": items}
