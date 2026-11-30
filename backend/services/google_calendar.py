"""Google Calendar: OAuth 2.0 web-server flow, freeBusy availability, app-owned events.

Scopes (verified against developers.google.com/workspace/calendar/api/auth, 2026-11-24):
* `calendar.events.freebusy` — requested first; accepted by `freeBusy.query`.
* `calendar.events.owned` — only when the user turns on event writing (incremental auth with
  `include_granted_scopes=true`). Narrowest scope that can create events on owned calendars.
* `calendar.calendarlist.readonly` — only when the user wants to pick calendars from a list.
* `calendar.events.readonly` — only when the user turns on *event import* (titles and times
  become Plan → Commitments). Read-only: imported events are never modified. Without it,
  freeBusy remains the fallback and busy blocks are imported as untitled "Busy" commitments.

Security: PKCE (S256) and a single-use, 10-minute `state` bound to the user; tokens encrypted at
rest; tokens and the client secret never leave the server. With freeBusy only, titles,
descriptions and attendees are never seen; with event import, only title, times, transparency,
event type and the user's own response are stored (no descriptions, attendees or locations), and
titles are never sent to the language model. Only events this app created (tracked in
`calendar_events`) are ever updated or deleted.
"""

import base64
import hashlib
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import AvailabilityException, CalendarBusyInterval, CalendarConnection, CalendarEvent, OAuthState, User
from . import intervals
from .crypto import decrypt, encrypt

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/calendar/v3"

SCOPE_FREEBUSY = "https://www.googleapis.com/auth/calendar.events.freebusy"
SCOPE_EVENTS = "https://www.googleapis.com/auth/calendar.events.owned"
SCOPE_CALENDAR_LIST = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
SCOPE_EVENTS_READ = "https://www.googleapis.com/auth/calendar.events.readonly"
GOOGLE_SOURCES = ("google", "google_busy")
STATE_TTL_SECONDS = 600

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Dependency-injection seam for tests (httpx.MockTransport)."""
    global _transport
    _transport = transport


def _http() -> httpx.Client:
    return httpx.Client(timeout=15.0, transport=_transport)


class CalendarError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _require_config() -> None:
    if not get_settings().google_configured:
        raise CalendarError("Google Calendar isn't configured on the server (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).", 503)


# ── OAuth ──────────────────────────────────────────────────────────────────


def start_authorization(db: Session, user: User, *, write: bool = False, calendar_list: bool = False,
                        import_events: bool = False) -> dict[str, Any]:
    _require_config()
    s = get_settings()
    scopes = ([SCOPE_FREEBUSY] + ([SCOPE_EVENTS] if write else [])
              + ([SCOPE_CALENDAR_LIST] if calendar_list or import_events else [])
              + ([SCOPE_EVENTS_READ] if import_events else []))
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    db.add(OAuthState(
        state_hash=_sha256(state), user_id=user.id, code_verifier_enc=encrypt(verifier),
        scopes=scopes, expires_at=int(time.time()) + STATE_TTL_SECONDS,
    ))
    db.commit()
    params = {
        "client_id": s.google_client_id,
        "redirect_uri": s.google_redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "state": state,
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return {"authorization_url": f"{AUTH_URL}?{urlencode(params)}", "scopes": scopes}


def complete_authorization(db: Session, state: str, code: str) -> CalendarConnection:
    _require_config()
    s = get_settings()
    row = db.scalar(select(OAuthState).where(OAuthState.state_hash == _sha256(state)))
    if row is None or row.used or row.expires_at < time.time():
        raise CalendarError("This sign-in link is invalid or expired. Start the connection again.", 400)
    row.used = True
    db.commit()
    with _http() as http:
        resp = http.post(TOKEN_URL, data={
            "code": code,
            "client_id": s.google_client_id,
            "client_secret": s.google_client_secret,
            "redirect_uri": s.google_redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": decrypt(row.code_verifier_enc),
        })
    if resp.status_code != 200:
        raise CalendarError(f"Google rejected the authorization code ({_oauth_error(resp)}).", 400)
    tokens = resp.json()
    granted = set((tokens.get("scope") or "").split())
    if SCOPE_FREEBUSY not in granted:
        raise CalendarError("Calendar availability permission wasn't granted, so nothing was connected.", 400)

    conn = db.scalar(select(CalendarConnection).where(CalendarConnection.user_id == row.user_id))
    if conn is None:
        conn = CalendarConnection(user_id=row.user_id, selected_calendars=["primary"])
        db.add(conn)
    conn.access_token_enc = encrypt(tokens["access_token"])
    if tokens.get("refresh_token"):
        conn.refresh_token_enc = encrypt(tokens["refresh_token"])
    conn.expires_at = int(time.time()) + int(tokens.get("expires_in", 3600))
    conn.scopes = sorted(granted | set(conn.scopes or []))
    conn.status = "connected"
    conn.last_error = None
    db.commit()
    return conn


def _oauth_error(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        return str(body.get("error") or resp.status_code)  # never echo token material
    except ValueError:
        return str(resp.status_code)


def get_connection(db: Session, user: User) -> CalendarConnection | None:
    return db.scalar(select(CalendarConnection).where(CalendarConnection.user_id == user.id))


def access_token(db: Session, conn: CalendarConnection, force_refresh: bool = False) -> str:
    if not force_refresh and conn.expires_at and conn.expires_at - 60 > time.time():
        return decrypt(conn.access_token_enc)
    if not conn.refresh_token_enc:
        conn.status = "reauth_required"
        db.commit()
        raise CalendarError("Google access expired. Reconnect your calendar.", 401)
    s = get_settings()
    with _http() as http:
        resp = http.post(TOKEN_URL, data={
            "client_id": s.google_client_id,
            "client_secret": s.google_client_secret,
            "refresh_token": decrypt(conn.refresh_token_enc),
            "grant_type": "refresh_token",
        })
    if resp.status_code != 200:
        conn.status = "reauth_required"
        conn.last_error = f"token refresh failed: {_oauth_error(resp)}"
        db.commit()
        raise CalendarError("Google access was revoked or expired. Reconnect your calendar.", 401)
    tokens = resp.json()
    conn.access_token_enc = encrypt(tokens["access_token"])
    conn.expires_at = int(time.time()) + int(tokens.get("expires_in", 3600))
    if tokens.get("scope"):
        conn.scopes = sorted(set(tokens["scope"].split()) | set(conn.scopes or []))
    conn.status = "connected"
    db.commit()
    return tokens["access_token"]


def _api(db: Session, conn: CalendarConnection, method: str, path: str, **kwargs: Any) -> httpx.Response:
    for attempt in range(2):
        token = access_token(db, conn, force_refresh=attempt == 1)
        with _http() as http:
            resp = http.request(method, f"{API}{path}", headers={"Authorization": f"Bearer {token}"}, **kwargs)
        if resp.status_code != 401:
            break
    if resp.status_code == 403:
        raise CalendarError("Google Calendar denied this request: the needed permission isn't granted.", 403)
    if resp.status_code == 429 or resp.status_code >= 500:
        raise CalendarError(f"Google Calendar is unavailable right now ({resp.status_code}).", 502)
    return resp


def disconnect(db: Session, user: User) -> bool:
    conn = get_connection(db, user)
    if conn is None:
        return False
    token_enc = conn.refresh_token_enc or conn.access_token_enc
    try:
        with _http() as http:
            http.post(REVOKE_URL, data={"token": decrypt(token_enc)})
    except (httpx.HTTPError, ValueError) as exc:  # best effort; local data is removed regardless
        log.warning("Token revocation failed (%s)", type(exc).__name__)
    db.execute(delete(CalendarBusyInterval).where(CalendarBusyInterval.user_id == user.id))
    db.execute(delete(AvailabilityException).where(AvailabilityException.user_id == user.id,
                                                   AvailabilityException.source.in_(GOOGLE_SOURCES)))
    db.delete(conn)
    db.commit()
    return True


def has_scope(conn: CalendarConnection | None, scope: str) -> bool:
    return bool(conn and scope in (conn.scopes or []))


# ── Availability ───────────────────────────────────────────────────────────


def _epoch(rfc3339: str) -> int:
    return int(datetime.fromisoformat(rfc3339.replace("Z", "+00:00")).timestamp())


def sync_busy(db: Session, user: User, days: int = 7, calendars: list[str] | None = None) -> dict[str, Any]:
    conn = get_connection(db, user)
    if conn is None:
        raise CalendarError("Google Calendar isn't connected.", 409)
    if calendars:
        conn.selected_calendars = calendars
    now = datetime.now(timezone.utc)
    body = {
        "timeMin": now.isoformat().replace("+00:00", "Z"),
        "timeMax": (now + timedelta(days=days)).isoformat().replace("+00:00", "Z"),
        "items": [{"id": c} for c in conn.selected_calendars or ["primary"]],
    }
    resp = _api(db, conn, "POST", "/freeBusy", json=body)
    if resp.status_code != 200:
        raise CalendarError(f"freeBusy failed ({resp.status_code}).", 502)
    data = resp.json()
    raw: list[tuple[int, int]] = []
    errors: list[str] = []
    for cal_id, cal in (data.get("calendars") or {}).items():
        for err in cal.get("errors") or []:
            errors.append(f"{'primary' if cal_id == 'primary' else 'a selected calendar'}: {err.get('reason')}")
        for b in cal.get("busy") or []:
            raw.append((_epoch(b["start"]), _epoch(b["end"])))
    merged = intervals.merge(raw)
    db.execute(delete(CalendarBusyInterval).where(CalendarBusyInterval.user_id == user.id))
    db.add_all(CalendarBusyInterval(user_id=user.id, start_epoch=s, end_epoch=e) for s, e in merged)
    # freeBusy fallback → untitled "Busy" commitments (exclusions survive a re-sync of the same block)
    excluded = {r.external_id for r in db.scalars(select(AvailabilityException).where(
        AvailabilityException.user_id == user.id, AvailabilityException.source == "google_busy",
        AvailabilityException.excluded.is_(True)))}
    db.execute(delete(AvailabilityException).where(AvailabilityException.user_id == user.id,
                                                   AvailabilityException.source == "google_busy"))
    tz = _user_tz(user)
    own = [(e.start_epoch, e.end_epoch) for e in db.scalars(select(CalendarEvent).where(
        CalendarEvent.user_id == user.id, CalendarEvent.status == "active"))]
    for s_, e_ in without_own_blocks(merged, own):  # our exported sessions aren't commitments
        ext = f"busy:{s_}-{e_}"
        db.add(AvailabilityException(user_id=user.id, source="google_busy", external_id=ext, kind="blocked",
                                     title=None, start_epoch=s_, end_epoch=e_, blocking=True, excluded=ext in excluded,
                                     synced_at=now, **_display(s_, e_, tz, False)))
    conn.last_sync_at = now
    conn.last_error = "; ".join(errors) or None
    db.commit()
    return {"busy_intervals": len(merged), "raw_intervals": len(raw), "errors": errors, "synced_at": now.isoformat()}


def busy_intervals(db: Session, user_id: int, start: int, end: int) -> list[tuple[int, int]]:
    """Blocking, not-excluded Google commitments (imported events or freeBusy blocks), merged.

    freeBusy blocks include the events this app exported; blocks made up only of those are
    ignored (imported events already skip them by their private property). A real event at
    exactly an exported session's time is indistinguishable in freeBusy; event import isn't.
    """
    rows = list(db.scalars(
        select(AvailabilityException).where(
            AvailabilityException.user_id == user_id,
            AvailabilityException.source.in_(GOOGLE_SOURCES),
            AvailabilityException.blocking.is_(True),
            AvailabilityException.excluded.is_(False),
            AvailabilityException.end_epoch > start,
            AvailabilityException.start_epoch < end,
        )
    ))
    own = [(e.start_epoch, e.end_epoch) for e in db.scalars(select(CalendarEvent).where(
        CalendarEvent.user_id == user_id, CalendarEvent.status == "active",
        CalendarEvent.end_epoch > start, CalendarEvent.start_epoch < end))]
    imported = [(r.start_epoch, r.end_epoch) for r in rows if r.source == "google"]
    free_busy = without_own_blocks(intervals.merge((r.start_epoch, r.end_epoch) for r in rows if r.source == "google_busy"), own)
    return intervals.merge(imported + free_busy)


# ── Event import (calendar.events.readonly) ─────────────────────────────────


def _user_tz(user: User) -> ZoneInfo:
    try:
        return ZoneInfo(user.timezone or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _display(start: int, end: int, tz: ZoneInfo, all_day: bool) -> dict[str, Any]:
    """date/start_local/end_local for the commitments list (clipped to the start day)."""
    a = datetime.fromtimestamp(start, tz)
    b = datetime.fromtimestamp(end, tz)
    start_local = "00:00" if all_day else a.strftime("%H:%M")
    end_local = "23:59" if all_day or b.date() != a.date() else b.strftime("%H:%M")
    if end_local <= start_local:
        end_local = "23:59" if start_local < "23:59" else start_local
        if end_local == start_local:
            start_local = "23:58"
    return {"date": a.date(), "start_local": start_local, "end_local": end_local, "all_day": all_day}


def _event_times(ev: dict[str, Any], cal_tz: str) -> tuple[int, int, bool] | None:
    st, en = ev.get("start") or {}, ev.get("end") or {}
    if "dateTime" in st and "dateTime" in en:
        return _epoch(st["dateTime"]), _epoch(en["dateTime"]), False
    if "date" in st and "date" in en:  # all-day: midnight to midnight in the event's/calendar's zone
        try:
            zone = ZoneInfo(st.get("timeZone") or cal_tz or "UTC")
        except Exception:
            zone = ZoneInfo("UTC")
        a = datetime.fromisoformat(st["date"]).replace(tzinfo=zone)
        b = datetime.fromisoformat(en["date"]).replace(tzinfo=zone)
        return int(a.timestamp()), int(b.timestamp()), True
    return None


APP_PROPERTY = "fieldday_session"  # private extended property on events this app created


def is_app_event(ev: dict[str, Any], own_ids: set[str] = frozenset()) -> bool:
    """An event Sunpocket created (re-importing it would make a session clash with itself)."""
    private = ((ev.get("extendedProperties") or {}).get("private") or {})
    return APP_PROPERTY in private or ev.get("id") in own_ids


def without_own_blocks(blocks: list[tuple[int, int]], own: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """freeBusy blocks minus those made up *only* of our exported sessions.

    freeBusy merges everything, so a block that also contains other busy time is kept whole:
    a real meeting next to or over a session is never hidden (at worst a meeting right before
    a session also flags that session, which buffers usually do anyway).
    """
    return [b for b in blocks if intervals.subtract([b], own)]


def own_event_ids(db: Session, user_id: int) -> set[str]:
    return set(db.scalars(select(CalendarEvent.google_event_id).where(CalendarEvent.user_id == user_id)))


def classify(ev: dict[str, Any]) -> tuple[bool, str | None]:
    """(blocking, reason if not). Follows Google's semantics: transparency 'transparent' = free."""
    if ev.get("transparency") == "transparent":
        return False, "marked free"
    if ev.get("eventType") in ("workingLocation", "birthday"):
        return False, {"workingLocation": "working location", "birthday": "birthday"}[ev["eventType"]]
    for a in ev.get("attendees") or []:
        if a.get("self") and a.get("responseStatus") == "declined":
            return False, "declined"
    return True, None


def list_events(db: Session, conn: CalendarConnection, calendar_id: str, time_min: datetime, time_max: datetime) -> tuple[list[dict], str]:
    from urllib.parse import quote

    items: list[dict] = []
    token = None
    cal_tz = "UTC"
    for _ in range(20):  # pagination guard
        params = {"timeMin": time_min.isoformat().replace("+00:00", "Z"), "timeMax": time_max.isoformat().replace("+00:00", "Z"),
                  "singleEvents": "true", "orderBy": "startTime", "maxResults": "250", "showDeleted": "false"}
        if token:
            params["pageToken"] = token
        resp = _api(db, conn, "GET", f"/calendars/{quote(calendar_id, safe='')}/events", params=params)
        if resp.status_code == 404:
            raise CalendarError(f"Calendar {calendar_id!r} wasn't found.", 404)
        if resp.status_code != 200:
            raise CalendarError(f"Listing events failed ({resp.status_code}).", 502)
        data = resp.json()
        cal_tz = data.get("timeZone") or cal_tz
        items.extend(data.get("items") or [])
        token = data.get("nextPageToken")
        if not token:
            break
    return items, cal_tz


def import_events(db: Session, user: User, days: int | None = None) -> dict[str, Any]:
    """Import events from the selected calendars into commitments (read-only on Google's side).

    Upserts by `calendar_id:event_id` (recurring events are expanded into instances, each with its
    own id), so re-imports never duplicate. Events gone from a calendar inside the window are
    removed. If a calendar can't be read, its previous snapshot is kept untouched.
    Returns counts and the changed blocking intervals (for conflict detection).
    """
    conn = get_connection(db, user)
    if conn is None:
        raise CalendarError("Google Calendar isn't connected.", 409)
    if not has_scope(conn, SCOPE_EVENTS_READ):
        raise CalendarError("Event import needs permission to read event details. Allow it under You → Google Calendar.", 403)
    s = get_settings()
    now = datetime.now(timezone.utc)
    horizon = days or (s.planning_horizon_days + 1)
    time_min, time_max = now - timedelta(days=1), now + timedelta(days=horizon)
    tz = _user_tz(user)
    counts = {"added": 0, "updated": 0, "removed": 0, "unchanged": 0, "own_skipped": 0}
    own_ids = own_event_ids(db, user.id)
    changed: list[tuple[int, int]] = []
    errors: list[str] = []
    ok_calendars: list[str] = []
    for cal in conn.selected_calendars or ["primary"]:
        try:
            items, cal_tz = list_events(db, conn, cal, time_min, time_max)
        except CalendarError as exc:
            errors.append(f"{'primary' if cal == 'primary' else 'a selected calendar'}: {exc}")
            continue
        ok_calendars.append(cal)
        existing = {r.external_id: r for r in db.scalars(select(AvailabilityException).where(
            AvailabilityException.user_id == user.id, AvailabilityException.source == "google",
            AvailabilityException.calendar_id == cal))}
        seen: set[str] = set()
        for ev in items:
            if ev.get("status") == "cancelled":
                continue
            if is_app_event(ev, own_ids):  # our own exported session: not a commitment
                counts["own_skipped"] += 1
                continue
            times = _event_times(ev, cal_tz)
            if times is None or times[1] <= times[0]:
                continue
            start, end, all_day = times
            ext = f"{cal}:{ev['id']}"
            if ext in seen:
                continue
            seen.add(ext)
            blocking, why = classify(ev)
            title = ev.get("summary") or ("Busy" if ev.get("visibility") in ("private", "confidential") else "(no title)")
            fields = dict(start_epoch=start, end_epoch=end, blocking=blocking, status_detail=why, title=title[:500],
                          recurring_event_id=ev.get("recurringEventId"), remote_updated=ev.get("updated"),
                          synced_at=now, **_display(start, end, tz, all_day))
            row = existing.get(ext)
            if row is None:
                db.add(AvailabilityException(user_id=user.id, source="google", external_id=ext, calendar_id=cal,
                                             kind="blocked", excluded=False, **fields))
                counts["added"] += 1
                if blocking:
                    changed.append((start, end))
            else:
                moved = (row.start_epoch, row.end_epoch, row.blocking) != (start, end, blocking)
                for k, v in fields.items():
                    setattr(row, k, v)
                if moved:
                    counts["updated"] += 1
                    changed.append((start, end))
                else:
                    counts["unchanged"] += 1
        for ext, row in existing.items():
            in_window = (row.end_epoch or 0) > time_min.timestamp() and (row.start_epoch or 0) < time_max.timestamp()
            if ext not in seen and in_window:
                if row.blocking and not row.excluded:
                    changed.append((row.start_epoch, row.end_epoch))
                db.delete(row)
                counts["removed"] += 1
    if ok_calendars:
        # event import supersedes the untitled freeBusy blocks
        db.execute(delete(AvailabilityException).where(AvailabilityException.user_id == user.id,
                                                       AvailabilityException.source == "google_busy"))
        conn.last_import_at = now
        conn.last_sync_at = now
    conn.last_error = "; ".join(errors) or None
    conn.import_summary = {**counts, "calendars": ok_calendars, "errors": errors, "at": now.isoformat()}
    db.commit()
    if not ok_calendars:
        raise CalendarError("Couldn't read any calendar; your last imported commitments are kept. " + "; ".join(errors), 502)
    return {**counts, "calendars": ok_calendars, "errors": errors, "changed_intervals": intervals.merge(changed),
            "synced_at": now.isoformat()}


def list_calendars(db: Session, user: User) -> list[dict[str, Any]]:
    conn = get_connection(db, user)
    if conn is None:
        raise CalendarError("Google Calendar isn't connected.", 409)
    selected = set(conn.selected_calendars or ["primary"])
    if not has_scope(conn, SCOPE_CALENDAR_LIST):
        return [{"id": c, "summary": "Primary calendar" if c == "primary" else c, "selected": True, "primary": c == "primary"}
                for c in sorted(selected)]
    resp = _api(db, conn, "GET", "/users/me/calendarList", params={"minAccessRole": "freeBusyReader"})
    if resp.status_code != 200:
        raise CalendarError(f"Listing calendars failed ({resp.status_code}).", 502)
    out = []
    for c in resp.json().get("items") or []:
        cid = c["id"]
        is_primary = bool(c.get("primary"))
        out.append({"id": cid, "summary": c.get("summaryOverride") or c.get("summary") or cid, "primary": is_primary,
                    "time_zone": c.get("timeZone"),
                    "selected": cid in selected or (is_primary and "primary" in selected)})
    return out


# ── App-owned events ───────────────────────────────────────────────────────


def event_id_for(user_id: int, session_id: int) -> str:
    """Deterministic Google event id (base32hex: a–v, 0–9), so retries can't create duplicates."""
    raw = f"fieldday:{user_id}:{session_id}".encode()  # pre-rename seed: keeps ids of synced events stable
    return "fd" + base64.b32hexencode(raw).decode().lower().rstrip("=")


def _session_label(plan: Any, session: Any) -> str:
    from .activities import label
    from .planner import goal_for

    g = goal_for(plan, session.candidate)
    return g.label or label(g.activity)


def _event_body(session: Any, plan: Any, event_id: str | None = None) -> dict[str, Any]:
    tz = plan.location.timezone
    c = session.candidate
    minutes = (c.end_epoch - c.start_epoch) // 60
    body = {
        "summary": f"{_session_label(plan, session)} ({minutes} min)",
        "description": "Planned by Sunpocket."
        + (" Tentative: no forecast for this day yet." if c.display.get("provisional") else ""),
        "start": {"dateTime": datetime.fromtimestamp(c.start_epoch, ZoneInfo(tz)).isoformat(), "timeZone": tz},
        "end": {"dateTime": datetime.fromtimestamp(c.end_epoch, ZoneInfo(tz)).isoformat(), "timeZone": tz},
        "transparency": "opaque",
        # Property keys predate the rename; kept so existing events stay recognised.
        "extendedProperties": {"private": {"fieldday_session": str(session.id), "fieldday_plan": str(plan.id)}},
    }
    if event_id:
        body["id"] = event_id
    return body


def _writable(db: Session, user: User) -> CalendarConnection:
    conn = get_connection(db, user)
    if conn is None:
        raise CalendarError("Google Calendar isn't connected.", 409)
    if not has_scope(conn, SCOPE_EVENTS):
        raise CalendarError("Adding events needs calendar write permission. Reconnect with event writing turned on.", 403)
    return conn


def create_event(db: Session, user: User, session: Any, plan: Any) -> tuple[CalendarEvent, bool]:
    """Idempotent: returns (event, created). An existing event for the session is returned as is."""
    existing = db.scalar(select(CalendarEvent).where(CalendarEvent.user_id == user.id, CalendarEvent.session_id == session.id))
    if existing and existing.status == "active":
        return existing, False
    conn = _writable(db, user)
    event_id = event_id_for(user.id, session.id)
    resp = _api(db, conn, "POST", "/calendars/primary/events", json=_event_body(session, plan, event_id))
    if resp.status_code == 409:  # created by an earlier attempt whose response was lost
        resp = _api(db, conn, "PUT", f"/calendars/primary/events/{event_id}", json=_event_body(session, plan))
    if resp.status_code not in (200, 201):
        raise CalendarError(f"Google Calendar couldn't create the event ({resp.status_code}).", 502)
    c = session.candidate
    if existing:
        existing.status, existing.start_epoch, existing.end_epoch = "active", c.start_epoch, c.end_epoch
        row = existing
    else:
        row = CalendarEvent(user_id=user.id, session_id=session.id, plan_id=plan.id, google_event_id=event_id,
                            calendar_id="primary", start_epoch=c.start_epoch, end_epoch=c.end_epoch)
        db.add(row)
    db.commit()
    return row, True


def _tracked(db: Session, user: User, google_event_id: str) -> CalendarEvent:
    row = db.scalar(select(CalendarEvent).where(CalendarEvent.user_id == user.id, CalendarEvent.google_event_id == google_event_id))
    if row is None or row.status != "active":
        raise CalendarError("That event wasn't created by Sunpocket, so it won't be changed.", 404)
    return row


def update_event(db: Session, user: User, google_event_id: str, session: Any, plan: Any) -> CalendarEvent:
    row = _tracked(db, user, google_event_id)
    conn = _writable(db, user)
    resp = _api(db, conn, "PATCH", f"/calendars/{row.calendar_id}/events/{google_event_id}", json=_event_body(session, plan))
    if resp.status_code != 200:
        raise CalendarError(f"Google Calendar couldn't update the event ({resp.status_code}).", 502)
    c = session.candidate
    row.session_id, row.plan_id, row.start_epoch, row.end_epoch = session.id, plan.id, c.start_epoch, c.end_epoch
    db.commit()
    return row


def delete_event(db: Session, user: User, google_event_id: str) -> None:
    row = _tracked(db, user, google_event_id)
    conn = _writable(db, user)
    resp = _api(db, conn, "DELETE", f"/calendars/{row.calendar_id}/events/{google_event_id}")
    if resp.status_code not in (200, 204, 404, 410):
        raise CalendarError(f"Google Calendar couldn't delete the event ({resp.status_code}).", 502)
    row.status = "deleted"
    db.commit()


# ── Export a plan (preview, then confirmed write) ───────────────────────────


def _local(epoch: int, tz: str) -> str:
    return datetime.fromtimestamp(epoch, ZoneInfo(tz)).isoformat()


def export_plan(db: Session, user: User, plan: Any, session_ids: list[int] | None = None, *,
                apply: bool = False, remove_event_ids: list[str] = ()) -> dict[str, Any]:
    """What exporting `plan` would do (apply=False), or do it (apply=True, after user confirmation).

    Per upcoming session: `create`, `update` (its event exists at another time, or an event from an
    earlier plan version sits at exactly this time and is reused instead of duplicated), or
    `unchanged`. `stale`: active events this app created for sessions no longer in this plan
    (e.g. an older plan version); they're removed only if listed in `remove_event_ids`.
    """
    now = int(datetime.now(timezone.utc).timestamp())
    tz = plan.location.timezone
    upcoming = sorted((s for s in plan.sessions if s.candidate.start_epoch > now), key=lambda s: s.candidate.start_epoch)
    wanted = [s for s in upcoming if session_ids is None or s.id in set(session_ids)]
    tracked = list(db.scalars(select(CalendarEvent).where(CalendarEvent.user_id == user.id, CalendarEvent.status == "active")))
    plan_session_ids = {s.id for s in plan.sessions}
    by_session = {e.session_id: e for e in tracked}
    reusable = {(e.start_epoch, e.end_epoch): e for e in tracked if e.session_id not in plan_session_ids and e.end_epoch > now}
    events, reused = [], set()
    for s in wanted:
        c = s.candidate
        row = by_session.get(s.id)
        if row is None and (c.start_epoch, c.end_epoch) in reusable:
            row = reusable[(c.start_epoch, c.end_epoch)]
            reused.add(row.google_event_id)
        if row is None:
            action = "create"
        elif row.session_id == s.id and (row.start_epoch, row.end_epoch) == (c.start_epoch, c.end_epoch):
            action = "unchanged"
        else:
            action = "update"
        body = _event_body(s, plan)
        events.append({"session_id": s.id, "action": action, "event_id": row.google_event_id if row else None,
                       "summary": body["summary"], "description": body["description"],
                       "start_local": _local(c.start_epoch, tz), "end_local": _local(c.end_epoch, tz)})
    stale = [{"event_id": e.google_event_id, "start_local": _local(e.start_epoch, tz), "end_local": _local(e.end_epoch, tz),
              "reason": "from an older version of your plan" if e.plan_id != plan.id else "session removed from this plan"}
             for e in tracked if e.session_id not in plan_session_ids and e.end_epoch > now and e.google_event_id not in reused]
    conn = get_connection(db, user)
    out = {
        "plan_id": plan.id, "plan_status": plan.status, "timezone": tz,
        "configured": get_settings().google_configured, "connected": conn is not None,
        "can_write": has_scope(conn, SCOPE_EVENTS), "calendar": "primary",
        "events": events, "stale": stale,
        "summary": {a: sum(1 for e in events if e["action"] == a) for a in ("create", "update", "unchanged")},
    }
    if not apply:
        return out
    if plan.status != "accepted":
        raise CalendarError("Accept the plan before adding it to Google Calendar.", 409)
    _writable(db, user)
    sessions = {s.id: s for s in wanted}
    done = {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
    for e in events:
        s = sessions[e["session_id"]]
        if e["action"] == "create":
            create_event(db, user, s, plan)
            done["created"] += 1
        elif e["action"] == "update":
            row = _tracked(db, user, e["event_id"])
            if row.session_id != s.id:  # reuse an older version's event: free the (user, session) slot
                db.execute(delete(CalendarEvent).where(CalendarEvent.user_id == user.id, CalendarEvent.session_id == s.id,
                                                       CalendarEvent.status != "active"))
            update_event(db, user, e["event_id"], s, plan)
            done["updated"] += 1
        else:
            done["unchanged"] += 1
    stale_ids = {x["event_id"] for x in stale}
    for event_id in remove_event_ids:
        if event_id not in stale_ids:
            raise CalendarError("Only events from older plan versions can be removed here.", 400)
        delete_event(db, user, event_id)
        done["removed"] += 1
    return {**out, "applied": done}
