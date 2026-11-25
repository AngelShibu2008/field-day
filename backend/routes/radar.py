"""Phase 2: radar, nowcasts and alerts for a saved location."""

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from ..deps import DB, CurrentUser, owned
from ..models import Location
from ..services import alerts
from ..services.radar import service as radar

router = APIRouter(prefix="/api")


def _loc(db, location_id: int, user) -> Location:
    return owned(db.get(Location, location_id), user, "Location")


@router.get("/radar/{location_id}")
def radar_latest(location_id: int, user: CurrentUser, db: DB):
    """Latest observed MRMS frame around the location (or `available: false` with a reason)."""
    return radar.latest(db, _loc(db, location_id, user))


@router.get("/radar/{location_id}/timeline")
def radar_timeline(location_id: int, user: CurrentUser, db: DB, method: str = "optical_flow"):
    """Observed frames, then predicted frames (clearly marked `observed: false`)."""
    if method not in ("optical_flow", "persistence", "steps"):
        raise HTTPException(422, "method must be optical_flow, persistence or steps")
    return radar.timeline(db, _loc(db, location_id, user), method)


@router.get("/radar/{location_id}/motion")
def radar_motion(location_id: int, user: CurrentUser, db: DB):
    return radar.motion(db, _loc(db, location_id, user))


@router.get("/radar/{location_id}/image/{kind}/{epoch}.png")
def radar_image(location_id: int, kind: str, epoch: int, user: CurrentUser, db: DB):
    png = radar.image_png(db, _loc(db, location_id, user), kind, epoch)
    if png is None:
        raise HTTPException(404, "Frame not available")
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=600"})


@router.get("/radar/{location_id}/sessions")
def radar_sessions(location_id: int, user: CurrentUser, db: DB):
    """Radar rain risk for your sessions in the next hour or two, per activity rain limit."""
    return radar.session_risks(db, user, _loc(db, location_id, user))


@router.get("/nowcast/{location_id}")
def nowcast(location_id: int, user: CurrentUser, db: DB):
    """Persistence and optical-flow point nowcasts: intensity, exceedance, arrival, quantiles, coverage."""
    return radar.point_nowcast(db, _loc(db, location_id, user))


@router.get("/nowcast/{location_id}/ensemble")
def nowcast_ensemble(location_id: int, user: CurrentUser, db: DB):
    """pySTEPS ensemble nowcast; `available: false` when pySTEPS isn't installed."""
    return radar.point_nowcast(db, _loc(db, location_id, user), ensemble=True)


@router.get("/alerts/{location_id}")
def location_alerts(location_id: int, user: CurrentUser, db: DB):
    loc = _loc(db, location_id, user)
    out = alerts.active_alerts(loc.lat, loc.lon)
    out["note"] = "The absence of an alert does not mean outdoor conditions are safe."
    return out
