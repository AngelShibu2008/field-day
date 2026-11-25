"""Google Calendar: OAuth 2.0 web-server flow, freeBusy availability, app-owned events.

Scopes (verified against developers.google.com/workspace/calendar/api/auth, 2026-11-24):
* `calendar.events.freebusy` — requested first; accepted by `freeBusy.query`.
* `calendar.events.owned` — only when the user turns on event writing (incremental auth with
  `include_granted_scopes=true`). Narrowest scope that can create events on owned calendars.
* `calendar.calendarlist.readonly` — only when the user wants to pick calendars from a list.

Security: PKCE (S256) and a single-use, 10-minute `state` bound to the user; tokens encrypted at
rest; tokens and the client secret never leave the server. Only freeBusy intervals are read, so
event titles, descriptions and attendees are never seen. Only events this app created (tracked in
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
from ..models import CalendarBusyInterval, CalendarConnection, CalendarEvent, OAuthState, User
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


def start_authorization(db: Session, user: User, *, write: bool = False, calendar_list: bool = False) -> dict[str, Any]:
    _require_config()
    s = get_settings()
    scopes = [SCOPE_FREEBUSY] + ([SCOPE_EVENTS] if write else []) + ([SCOPE_CALENDAR_LIST] if calendar_list else [])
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
    conn.last_sync_at = now
    conn.last_error = "; ".join(errors) or None
    db.commit()
    return {"busy_intervals": len(merged), "raw_intervals": len(raw), "errors": errors, "synced_at": now.isoformat()}


def busy_intervals(db: Session, user_id: int, start: int, end: int) -> list[tuple[int, int]]:
    rows = db.scalars(
        select(CalendarBusyInterval).where(
            CalendarBusyInterval.user_id == user_id,
            CalendarBusyInterval.end_epoch > start,
            CalendarBusyInterval.start_epoch < end,
        )
    )
    return intervals.merge((r.start_epoch, r.end_epoch) for r in rows)


# ── App-owned events ───────────────────────────────────────────────────────


def event_id_for(user_id: int, session_id: int) -> str:
    """Deterministic Google event id (base32hex: a–v, 0–9), so retries can't create duplicates."""
    raw = f"fieldday:{user_id}:{session_id}".encode()
    return "fd" + base64.b32hexencode(raw).decode().lower().rstrip("=")


def _event_body(session: Any, plan: Any, event_id: str | None = None) -> dict[str, Any]:
    tz = plan.location.timezone
    c = session.candidate
    minutes = (c.end_epoch - c.start_epoch) // 60
    body = {
        "summary": f"{plan.goal.activity.capitalize()} ({minutes} min)",
        "description": "Planned by fieldday."
        + (" Tentative: no forecast for this day yet." if c.display.get("provisional") else ""),
        "start": {"dateTime": datetime.fromtimestamp(c.start_epoch, ZoneInfo(tz)).isoformat(), "timeZone": tz},
        "end": {"dateTime": datetime.fromtimestamp(c.end_epoch, ZoneInfo(tz)).isoformat(), "timeZone": tz},
        "transparency": "opaque",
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
        raise CalendarError("That event wasn't created by fieldday, so it won't be changed.", 404)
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
