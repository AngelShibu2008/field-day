"""Radar orchestration: observed frame buffer → nowcasts → API payloads, images, candidate risk.

Results are cached in memory per (location, latest observation, method), so repeated requests
don't recompute. Every failure degrades to `available: false` with a reason; radar is never
replaced by invented data.

Weather fusion (documented heuristic baseline — no calibrated fusion exists yet):
    w_radar(lead) = max(0, 1 − lead / NOWCAST_HORIZON)
    p_fused = w·p_radar + (1 − w)·p_forecast
where p_radar is the neighbourhood exceedance (optical flow) or the ensemble frequency (STEPS)
and p_forecast is WeatherAPI's chance of rain. Missing radar → p_forecast only, flagged.
"""

from __future__ import annotations

import io
import logging
import threading
from datetime import datetime, timezone
from typing import Any

import numpy as np
from sqlalchemy.orm import Session

from ...config import get_settings
from ...models import Location, NowcastRun
from . import nowcast as nc
from .grid import LEGEND, MetricFrame, colorize, local_projection
from .provider import RadarUnavailable, get_provider

log = logging.getLogger(__name__)
ATTRIBUTION = "Radar: NOAA/NSSL Multi-Radar Multi-Sensor (MRMS) PrecipRate"
_cache: dict[tuple, Any] = {}
_lock = threading.Lock()


def observed(db: Session, location: Location) -> list[MetricFrame]:
    frames = get_provider().frames(db, location)
    frames = sorted(frames, key=lambda f: f.valid_epoch)
    if len({f.values.shape for f in frames}) != 1:
        raise RadarUnavailable("radar frames are not on the same grid")
    return frames


def nowcasts(db: Session, location: Location, frames: list[MetricFrame], methods=("persistence", "optical_flow")) -> dict[str, Any]:
    s = get_settings()
    out: dict[str, Any] = {}
    init = frames[-1].valid_epoch
    for m in methods:
        key = (location.id, init, m, len(frames))
        with _lock:
            hit = _cache.get(key)
        if hit is None:
            try:
                if m == "persistence":
                    hit = nc.persistence(frames, s.nowcast_horizon_minutes, s.nowcast_step_minutes)
                elif m == "optical_flow":
                    hit = nc.optical_flow(frames, s.nowcast_horizon_minutes, s.nowcast_step_minutes)
                else:  # STEPS is expensive: compute in a background thread, report "computing" meanwhile
                    hit = _steps_background(key, frames)
            except nc.NowcastUnavailable as exc:
                hit = exc
            except ImportError as exc:
                hit = nc.NowcastUnavailable(f"{exc.name} is not installed")
            with _lock:
                if not isinstance(hit, Computing):
                    _cache[key] = hit
                for k in [k for k in _cache if k[0] == location.id and k[1] < init - 3 * 3600]:
                    _cache.pop(k, None)
            if isinstance(hit, nc.Nowcast):
                db.add(NowcastRun(location_id=location.id, method=m, init_epoch=init, horizon_minutes=s.nowcast_horizon_minutes,
                                  step_minutes=hit.step_s // 60, members=hit.members,
                                  summary={k: v for k, v in nc.point_summary(hit, s.rain_threshold_mm_per_hour).items() if k != "series"}))
                db.commit()
        out[m] = hit
    return out


class Computing(nc.NowcastUnavailable):
    """The ensemble nowcast is being computed in the background."""


_running: set[tuple] = set()


def _steps_background(key: tuple, frames: list[MetricFrame]) -> Any:
    try:
        import pysteps  # noqa: F401
    except Exception as exc:
        return nc.NowcastUnavailable(f"pySTEPS is not available ({type(exc).__name__})")
    s = get_settings()
    with _lock:
        if key in _running:
            return Computing("The ensemble nowcast is being computed; try again in about 30 seconds.")
        _running.add(key)

    def work():
        try:
            result: Any = nc.steps_ensemble(frames, s.nowcast_horizon_minutes, s.nowcast_ensemble_members)
        except Exception as exc:  # keep the failure visible instead of retrying forever
            result = nc.NowcastUnavailable(f"STEPS failed ({type(exc).__name__}: {exc})"[:300])
        with _lock:
            _cache[key] = result
            _running.discard(key)

    threading.Thread(target=work, name="steps-nowcast", daemon=True).start()
    return Computing("The ensemble nowcast is being computed; try again in about 30 seconds.")


def state(db: Session, location: Location, methods=("persistence", "optical_flow")) -> dict[str, Any]:
    try:
        frames = observed(db, location)
    except RadarUnavailable as exc:
        return {"available": False, "reason": str(exc)}
    except ImportError as exc:  # ecCodes / pyproj / OpenCV not installed
        return {"available": False, "reason": f"Radar libraries are not installed ({exc.name})."}
    return {"available": True, "frames": frames, "nowcasts": nowcasts(db, location, frames, methods)}


def bounds(frame_center: tuple[float, float], n: int, res_m: float) -> list[list[float]]:
    """Lat/lon bounds of the square metric grid (Leaflet [[s, w], [n, e]]); the aeqd square is
    drawn as a lat/lon rectangle, an approximation good to well under one cell at this extent."""
    to_xy, to_ll = local_projection(*frame_center)
    half = (n / 2) * res_m
    lon_w, lat_s = to_ll.transform(-half, -half)
    lon_e, lat_n = to_ll.transform(half, half)
    return [[lat_s, lon_w], [lat_n, lon_e]]


def frame_meta(location: Location, kind: str, epoch: int, frame_values: np.ndarray, res_m: float, center, lead: int | None = None) -> dict[str, Any]:
    finite = frame_values[np.isfinite(frame_values)]
    category = {"observed": "observed", "steps": "probabilistic"}.get(kind, "deterministic")
    return {
        "kind": kind, "observed": kind == "observed", "category": category,
        "category_label": {"observed": "Observed radar", "deterministic": "Deterministic prediction",
                           "probabilistic": "Probabilistic prediction (ensemble mean)"}[category],
        "valid_epoch": epoch,
        "valid_time": datetime.fromtimestamp(epoch, timezone.utc).isoformat(), "lead_min": lead,
        "image_url": f"/api/radar/{location.id}/image/{kind}/{epoch}.png",
        "coverage": round(float(np.isfinite(frame_values).mean()), 4),
        "max_mmh": round(float(finite.max()), 2) if finite.size else None,
        "bounds": bounds(center, frame_values.shape[0], res_m),
    }


def latest(db: Session, location: Location) -> dict[str, Any]:
    st = state(db, location, methods=())
    if not st["available"]:
        return {"location_id": location.id, **st}
    f = st["frames"][-1]
    age = (datetime.now(timezone.utc).timestamp() - f.valid_epoch) / 60
    return {"location_id": location.id, "available": True, "provider": get_provider().name, "product": get_settings().radar_product,
            "units": "mm/h", "attribution": ATTRIBUTION, "age_minutes": round(age, 1), "point_mmh": f.point(),
            "point_coverage": f.point() is not None, "resolution_m": f.resolution_m, "legend": LEGEND,
            "frame": frame_meta(location, "observed", f.valid_epoch, f.values, f.resolution_m, f.center),
            "center": {"lat": location.lat, "lon": location.lon}}


def timeline(db: Session, location: Location, method: str = "optical_flow") -> dict[str, Any]:
    st = state(db, location, methods=(method,))
    if not st["available"]:
        return {"location_id": location.id, **st}
    frames = st["frames"]
    f0 = frames[-1]
    obs = [frame_meta(location, "observed", f.valid_epoch, f.values, f.resolution_m, f.center) for f in frames]
    pred = []
    n = st["nowcasts"][method]
    note = None
    if isinstance(n, nc.Nowcast):
        grids = nc.ensemble_mean(n.grids) if n.members > 1 else n.grids
        for k, lead in enumerate(n.leads_min):
            pred.append(frame_meta(location, method, n.init_epoch + lead * 60, grids[k], n.resolution_m, f0.center, lead))
    else:
        note = str(n)
    return {"location_id": location.id, "available": True, "attribution": ATTRIBUTION, "legend": LEGEND,
            "observed": obs, "predicted": pred, "method": method, "predicted_note": note,
            "center": {"lat": location.lat, "lon": location.lon}}


def motion(db: Session, location: Location, stride: int = 10) -> dict[str, Any]:
    st = state(db, location, methods=("optical_flow",))
    if not st["available"]:
        return {"location_id": location.id, **st}
    n = st["nowcasts"]["optical_flow"]
    if not isinstance(n, nc.Nowcast) or n.motion is None:
        return {"location_id": location.id, "available": False, "reason": str(n)}
    u, v = n.motion.velocity()
    f0 = st["frames"][-1]
    size = f0.size
    to_xy, to_ll = local_projection(*f0.center)
    vectors = []
    for r in range(stride // 2, size, stride):
        for c in range(stride // 2, size, stride):
            x, y = (c - size // 2) * f0.resolution_m, (size // 2 - r) * f0.resolution_m
            lon, lat = to_ll.transform(x, y)
            vectors.append({"lat": round(lat, 4), "lon": round(lon, 4), "u_ms": round(float(u[r, c]), 2), "v_ms": round(float(v[r, c]), 2)})
    return {"location_id": location.id, "available": True, "method": "OpenCV Farnebäck optical flow (apparent motion)",
            "init_epoch": n.init_epoch, "mean_speed_ms": round(n.motion.mean_speed_ms, 2),
            "mean_direction_deg": None if n.motion.mean_direction_deg is None else round(n.motion.mean_direction_deg, 1),
            "direction_convention": "degrees from north the precipitation moves toward", "vectors": vectors,
            "note": "Optical flow estimates apparent motion of the rain field; it is not measured storm physics."}


def point_nowcast(db: Session, location: Location, ensemble: bool = False) -> dict[str, Any]:
    s = get_settings()
    methods = ("steps",) if ensemble else ("persistence", "optical_flow")
    st = state(db, location, methods=methods)
    if not st["available"]:
        return {"location_id": location.id, **st}
    f0 = st["frames"][-1]
    out: dict[str, Any] = {"location_id": location.id, "available": True, "attribution": ATTRIBUTION,
                           "observation_epoch": f0.valid_epoch, "observed_point_mmh": f0.point(),
                           "observed_coverage": round(f0.coverage(), 4), "threshold_mmh": s.rain_threshold_mm_per_hour,
                           "frames_used": len(st["frames"]),
                           "data_age_minutes": round((datetime.now(timezone.utc).timestamp() - f0.valid_epoch) / 60, 1),
                           "methods": {}}
    for m, n in st["nowcasts"].items():
        out["methods"][m] = nc.point_summary(n, s.rain_threshold_mm_per_hour) if isinstance(n, nc.Nowcast) else {"available": False, "reason": str(n)}
    if ensemble and not isinstance(st["nowcasts"]["steps"], nc.Nowcast):
        out["available"] = False
        out["computing"] = isinstance(st["nowcasts"]["steps"], Computing)
        out["reason"] = str(st["nowcasts"]["steps"])
    return out


def image_png(db: Session, location: Location, kind: str, epoch: int) -> bytes | None:
    import cv2

    st = state(db, location, methods=() if kind == "observed" else (kind,))
    if not st["available"]:
        return None
    grid = None
    if kind == "observed":
        grid = next((f.values for f in st["frames"] if f.valid_epoch == epoch), None)
    else:
        n = st["nowcasts"].get(kind)
        if isinstance(n, nc.Nowcast):
            for k, lead in enumerate(n.leads_min):
                if n.init_epoch + lead * 60 == epoch:
                    grid = nc.ensemble_mean(n.grids[:, k]) if n.members > 1 else n.grids[k]
    if grid is None:
        return None
    rgba = colorize(grid)
    ok, buf = cv2.imencode(".png", cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGRA))
    return bytes(buf) if ok else None


# ── Candidate radar features + fusion ──────────────────────────────────────


def annotate_candidates(db: Session, location: Location, drafts: list[Any], limits: Any, now: datetime) -> dict[str, Any]:
    """Add radar features to windows inside the nowcast horizon; fuse with the forecast; apply
    the rain hard limit to the fused probability. Returns a status dict for plan notes."""
    s = get_settings()
    if not s.radar_enabled:
        return {"used": False, "reason": "radar disabled"}
    horizon_end = now.timestamp() + s.nowcast_horizon_minutes * 60
    near = [d for d in drafts if d.start_epoch < horizon_end and d.end_epoch > now.timestamp()]
    if not near:
        return {"used": False, "reason": "no windows inside the radar horizon"}
    st = state(db, location, methods=("optical_flow",))
    if not st["available"]:
        for d in near:
            d.features["radar_missing"] = 1.0
        return {"used": False, "reason": st["reason"]}
    n = st["nowcasts"]["optical_flow"]
    if not isinstance(n, nc.Nowcast):
        n = st["nowcasts"].get("persistence") or nc.persistence(st["frames"], s.nowcast_horizon_minutes, s.nowcast_step_minutes)
    age = (now.timestamp() - st["frames"][-1].valid_epoch) / 60
    changed = 0
    for d in near:
        risk = nc.window_risk(n, d.start_epoch, d.end_epoch, s.rain_threshold_mm_per_hour)
        if risk is None or risk.get("radar_missing"):
            d.features["radar_missing"] = 1.0
            continue
        lead = max(0.0, (d.start_epoch - now.timestamp()) / 60)
        w = max(0.0, 1 - lead / s.nowcast_horizon_minutes)
        p_fc = max(d.features.get("rain_chance_max", 0), d.features.get("snow_chance_max", 0)) / 100
        fused = w * risk["radar_p_rain"] + (1 - w) * p_fc
        d.features.update({"radar_p_rain": round(risk["radar_p_rain"], 4), "radar_max_mmh": round(risk["radar_max_mmh"], 3),
                           "radar_missing": 0.0, "radar_weight": round(w, 3), "radar_age_min": round(age, 1),
                           "fusion_validated": 0.0,
                           "precip_prob_fused": round(fused * 100, 2)})
        if fused * 100 > limits.max_rain_chance and d.eligible:
            d.eligible = False
            d.violations = list(d.violations) + [f"radar nowcast: rain likely ({fused * 100:.0f}% fused, limit {limits.max_rain_chance}%)"]
            changed += 1
    return {"used": True, "method": n.method, "init_epoch": n.init_epoch, "windows": len(near), "made_ineligible": changed,
            "fusion": "heuristic: w = 1 − lead/horizon", "validated": False,
            "note": "Unvalidated heuristic blend of radar nowcast and forecast; weights are not fitted to verification data."}


def session_risks(db: Session, user: Any, location: Location) -> dict[str, Any]:
    """Radar risk for the user's upcoming sessions (accepted and suggested) inside the nowcast
    horizon, checked against each activity's own rain limit."""
    from sqlalchemy import select

    from ...models import Plan
    from .. import activities, planner

    s = get_settings()
    now = datetime.now(timezone.utc).timestamp()
    horizon_end = now + s.nowcast_horizon_minutes * 60
    plans = list(db.scalars(select(Plan).where(Plan.user_id == user.id, Plan.status.in_(("accepted", "draft", "proposed")))))
    upcoming = [(p, x) for p in plans for x in p.sessions if x.candidate.end_epoch > now and x.candidate.start_epoch < horizon_end]
    if not upcoming:
        return {"available": True, "sessions": [], "note": f"No sessions in the next {s.nowcast_horizon_minutes} minutes."}
    st = state(db, location, methods=("optical_flow",))
    if not st["available"]:
        return {"available": False, "reason": st["reason"]}
    n = st["nowcasts"]["optical_flow"]
    if not isinstance(n, nc.Nowcast):
        return {"available": False, "reason": str(n)}
    out = []
    for plan, x in upcoming:
        g = planner.goal_for(plan, x.candidate)
        limits, _ = planner.effective_preferences(db, user, location, g)
        r = nc.window_risk(n, x.candidate.start_epoch, x.candidate.end_epoch, s.rain_threshold_mm_per_hour) or {"radar_missing": 1.0}
        p = r.get("radar_p_rain")
        out.append({"session_id": x.id, "plan_id": plan.id, "suggested": plan.status != "accepted",
                    "activity": g.activity, "activity_label": g.label or activities.label(g.activity),
                    "start": datetime.fromtimestamp(x.candidate.start_epoch, timezone.utc).isoformat(),
                    "radar_p_rain": p, "radar_max_mmh": r.get("radar_max_mmh"), "radar_missing": bool(r.get("radar_missing")),
                    "rain_limit_pct": limits.max_rain_chance,
                    "over_limit": p is not None and p * 100 > limits.max_rain_chance,
                    "kind": "spatial fraction within 3 km (heuristic, not calibrated)"})
    return {"available": True, "method": "optical_flow", "init_epoch": n.init_epoch, "sessions": out}
