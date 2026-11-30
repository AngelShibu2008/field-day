"""Google Calendar endpoints. Manual availability and .ics export keep working without OAuth."""

from datetime import datetime, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..config import get_settings
from ..deps import DB, CurrentUser
from ..models import CalendarEvent, Plan, PlannedSession
from ..services import google_calendar as gc

router = APIRouter(prefix="/api/calendar")
callback_router = APIRouter()  # /auth/google/callback must match GOOGLE_REDIRECT_URI exactly


class SyncIn(BaseModel):
    days: int = Field(7, ge=1, le=31)
    calendars: list[str] | None = Field(None, max_length=10, description="Calendar IDs; default: the saved selection")


class EventIn(BaseModel):
    session_id: int
    confirm: bool = Field(False, description="Must be true: the user confirmed adding this event")


class EventPatch(BaseModel):
    session_id: int | None = Field(None, description="Session whose times the event should take; default: the original")
    confirm: bool = False


def _guarded(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except gc.CalendarError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None


def _session(db, user, session_id: int) -> tuple[PlannedSession, Plan]:
    session = db.get(PlannedSession, session_id)
    plan = db.get(Plan, session.plan_id) if session else None
    if session is None or plan is None or plan.user_id != user.id:
        raise HTTPException(404, "Session not found")
    return session, plan


def _event_out(e: CalendarEvent) -> dict:
    return {"event_id": e.google_event_id, "session_id": e.session_id, "plan_id": e.plan_id, "status": e.status,
            "start_epoch": e.start_epoch, "end_epoch": e.end_epoch}


@router.get("/connect")
def connect(user: CurrentUser, db: DB, write: bool = False, calendar_list: bool = False, import_events: bool = False):
    """Returns the Google consent URL. `write` adds event creation; `import_events` adds read-only
    event details (titles + times) for Plan → Commitments."""
    return _guarded(gc.start_authorization, db, user, write=write, calendar_list=calendar_list, import_events=import_events)


@callback_router.get("/auth/google/callback")
def oauth_callback(db: DB, state: str = "", code: str = "", error: str = ""):
    front = get_settings().frontend_url.rstrip("/")
    if error or not code or not state:
        return RedirectResponse(f"{front}/?{urlencode({'calendar': 'error', 'reason': error or 'missing_code'})}", 302)
    try:
        gc.complete_authorization(db, state, code)
    except gc.CalendarError as exc:
        return RedirectResponse(f"{front}/?{urlencode({'calendar': 'error', 'reason': str(exc)[:200]})}", 302)
    return RedirectResponse(f"{front}/?calendar=connected", 302)


@router.get("/status")
def status(user: CurrentUser, db: DB):
    s = get_settings()
    conn = gc.get_connection(db, user)
    events = db.scalars(select(CalendarEvent).where(CalendarEvent.user_id == user.id, CalendarEvent.status == "active")).all()
    return {
        "configured": s.google_configured,
        "connected": conn is not None,
        "status": conn.status if conn else None,
        "can_read_availability": gc.has_scope(conn, gc.SCOPE_FREEBUSY),
        "can_write_events": gc.has_scope(conn, gc.SCOPE_EVENTS),
        "can_import_events": gc.has_scope(conn, gc.SCOPE_EVENTS_READ),
        "can_list_calendars": gc.has_scope(conn, gc.SCOPE_CALENDAR_LIST),
        "last_import_at": conn.last_import_at if conn else None,
        "import_summary": conn.import_summary if conn else None,
        "selected_calendars": conn.selected_calendars if conn else [],
        "last_sync_at": conn.last_sync_at if conn else None,
        "last_error": conn.last_error if conn else None,
        "app_events": [_event_out(e) for e in events],
    }


@router.post("/sync")
def sync(body: SyncIn, user: CurrentUser, db: DB, replan: bool = True):
    """Sync now: imports events (or freeBusy blocks as a fallback) into commitments, reports
    sessions that now conflict, and proposes a replanned version when commitments changed."""
    from ..services import calendar_sync

    return _guarded(calendar_sync.sync_now, db, user, body.days, body.calendars, replan)


@router.post("/import")
def import_events(body: SyncIn, user: CurrentUser, db: DB, replan: bool = True):
    """Alias of /sync (spec name for the Plan tab's Calendar Import)."""
    return sync(body, user, db, replan)


class CalendarsIn(BaseModel):
    calendars: list[str] = Field(min_length=1, max_length=20)


@router.get("/calendars")
def calendars(user: CurrentUser, db: DB):
    return _guarded(gc.list_calendars, db, user)


@router.put("/calendars")
def select_calendars(body: CalendarsIn, user: CurrentUser, db: DB):
    conn = gc.get_connection(db, user)
    if conn is None:
        raise HTTPException(409, "Google Calendar isn't connected.")
    conn.selected_calendars = list(dict.fromkeys(body.calendars))
    db.commit()
    return {"selected_calendars": conn.selected_calendars}


@router.get("/conflicts")
def calendar_conflicts(user: CurrentUser, db: DB):
    from ..services import calendar_sync

    return {"conflicts": calendar_sync.conflicts(db, user)}


@router.get("/availability")
def availability(user: CurrentUser, db: DB, days: int = 7):
    """Merged busy intervals from Google (times only), in UTC and the user's local time."""
    tz = ZoneInfo(user.timezone or "UTC")
    now = int(datetime.now(timezone.utc).timestamp())
    busy = gc.busy_intervals(db, user.id, now, now + days * 86400)
    conn = gc.get_connection(db, user)
    return {
        "connected": conn is not None,
        "last_sync_at": conn.last_sync_at if conn else None,
        "timezone": tz.key,
        "busy": [{"start_utc": datetime.fromtimestamp(s, timezone.utc).isoformat(), "end_utc": datetime.fromtimestamp(e, timezone.utc).isoformat(),
                  "start_local": datetime.fromtimestamp(s, tz).isoformat(), "end_local": datetime.fromtimestamp(e, tz).isoformat()} for s, e in busy],
    }


@router.post("/events", status_code=201)
def create_event(body: EventIn, user: CurrentUser, db: DB):
    if not body.confirm:
        raise HTTPException(400, "Adding a calendar event needs explicit confirmation (confirm: true).")
    session, plan = _session(db, user, body.session_id)
    event, created = _guarded(gc.create_event, db, user, session, plan)
    return {**_event_out(event), "created": created}


@router.patch("/events/{event_id}")
def update_event(event_id: str, body: EventPatch, user: CurrentUser, db: DB):
    if not body.confirm:
        raise HTTPException(400, "Changing a calendar event needs explicit confirmation (confirm: true).")
    tracked = db.scalar(select(CalendarEvent).where(CalendarEvent.user_id == user.id, CalendarEvent.google_event_id == event_id))
    if tracked is None:
        raise HTTPException(404, "That event wasn't created by Sunpocket, so it won't be changed.")
    session, plan = _session(db, user, body.session_id or tracked.session_id)
    return _event_out(_guarded(gc.update_event, db, user, event_id, session, plan))


@router.delete("/events/{event_id}", status_code=204)
def delete_event(event_id: str, user: CurrentUser, db: DB, confirm: bool = False):
    if not confirm:
        raise HTTPException(400, "Deleting a calendar event needs explicit confirmation (?confirm=true).")
    _guarded(gc.delete_event, db, user, event_id)


class ExportIn(BaseModel):
    plan_id: int
    session_ids: list[int] | None = Field(None, description="Upcoming sessions to export; omit for the whole plan")
    remove_event_ids: list[str] = Field(default_factory=list, description="Stale events (from the preview) to delete")
    confirm: bool = False


def _export_plan(db, user, plan_id: int) -> Plan:
    plan = db.get(Plan, plan_id)
    if plan is None or plan.user_id != user.id:
        raise HTTPException(404, "Plan not found")
    return plan


@router.post("/export/preview")
def export_preview(body: ExportIn, user: CurrentUser, db: DB):
    """The events an export would create/update (and stale ones it could remove). Changes nothing."""
    return _guarded(gc.export_plan, db, user, _export_plan(db, user, body.plan_id), body.session_ids)


@router.post("/export")
def export(body: ExportIn, user: CurrentUser, db: DB):
    """Write the previewed events to Google Calendar. Needs confirm: true and an accepted plan."""
    if not body.confirm:
        raise HTTPException(400, "Exporting to Google Calendar needs explicit confirmation (confirm: true).")
    plan = _export_plan(db, user, body.plan_id)
    return _guarded(gc.export_plan, db, user, plan, body.session_ids, apply=True, remove_event_ids=body.remove_event_ids)


@router.delete("/connection", status_code=204)
def disconnect(user: CurrentUser, db: DB):
    """Revokes the Google token and deletes stored tokens and busy intervals."""
    if not gc.disconnect(db, user):
        raise HTTPException(404, "Google Calendar isn't connected")
