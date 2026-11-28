"""Calendar sync orchestration: import (or freeBusy fallback) → conflict detection → replanning.

Conflicts: future sessions of the user's accepted plans whose occupied interval (with buffers)
overlaps a blocking, non-excluded commitment. When the sync changed any blocking commitment and
an accepted plan exists, a calendar-triggered replan is run; it can only *propose* a new version
(Google events are never modified, accepted plans never changed without the user).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Plan, User
from . import explain, planner
from . import google_calendar as gc

log = logging.getLogger(__name__)


def conflicts(db: Session, user: User) -> list[dict[str, Any]]:
    now = int(datetime.now(timezone.utc).timestamp())
    out = []
    for plan in db.scalars(select(Plan).where(Plan.user_id == user.id, Plan.status == "accepted")):
        for s in plan.sessions:
            c = s.candidate
            if c.start_epoch <= now:
                continue
            b0 = (c.display or {}).get("busy_start_epoch") or c.start_epoch
            b1 = (c.display or {}).get("busy_end_epoch") or c.end_epoch
            hits = gc.busy_intervals(db, user.id, b0, b1)
            if any(s0 < b1 and b0 < e0 for s0, e0 in hits):
                out.append({"plan_id": plan.id, "session_id": s.id, "when": explain.when(c.display), "locked": s.locked,
                            "activity": planner.goal_for(plan, c).activity})
    return out


def sync_now(db: Session, user: User, days: int | None = None, calendars: list[str] | None = None,
             replan_on_change: bool = True) -> dict[str, Any]:
    conn = gc.get_connection(db, user)
    if conn is None:
        raise gc.CalendarError("Google Calendar isn't connected.", 409)
    if calendars:
        conn.selected_calendars = calendars
        db.commit()
    if gc.has_scope(conn, gc.SCOPE_EVENTS_READ):
        result = {"mode": "events", **gc.import_events(db, user, days)}
        changed = bool(result["added"] or result["updated"] or result["removed"])
    else:
        before = set(gc.busy_intervals(db, user.id, 0, 2**31 - 1))
        result = {"mode": "freebusy", **gc.sync_busy(db, user, days or 7, None)}
        changed = set(gc.busy_intervals(db, user.id, 0, 2**31 - 1)) != before
    result["changed"] = changed
    result["conflicts"] = conflicts(db, user)
    result["replans"] = []
    if replan_on_change and changed:
        from . import replan

        for plan in db.scalars(select(Plan).where(Plan.user_id == user.id, Plan.status == "accepted")).all():
            try:
                result["replans"].append({"plan_id": plan.id, **replan.replan(db, user, plan, trigger="calendar",
                                                                             refresh_weather=False)})
            except Exception as exc:  # weather provider down etc.: conflicts are still reported
                db.rollback()
                log.warning("Calendar-triggered replan failed: %s", type(exc).__name__)
                result["replans"].append({"plan_id": plan.id, "decision": "failed", "reason": str(exc)[:200]})
    return result
