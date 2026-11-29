"""Radar nowcasting: persistence, Farnebäck optical flow + semi-Lagrangian advection, pySTEPS.

All methods work on MetricFrames (same local metric grid, chronological). Missing data stays NaN
and propagates; it is never read as "no rain".

Optical flow (Model B)
    I = 255·log1p(R)/log1p(50) (NaN → 0) for each consecutive pair (Farnebäck, OpenCV);
    pair flows are averaged, then smoothed (Gaussian σ = 3 cells). The domain-mean motion d_mean
    comes from phase correlation of the same images (median over pairs; robust for displacements
    larger than the rain cells, where Farnebäck underestimates) and also seeds Farnebäck as its
    initial flow. Where there is little rain the
    local flow is not observable, so each pair's flow is blended toward d_mean with a confidence
    that requires rain in *both* frames:
        d_p = c_p·d_local,p + (1 − c_p)·d_mean,  c_p = min(1, min(Ra_smooth, Rb_smooth) / 1 mm/h)
    then averaged over pairs and smoothed.
    Velocity (m/s) = displacement (cells) · resolution / Δt; v is reported north-positive.
    Forecast: backward semi-Lagrangian advection with the field held constant in time, one
    sub-step per output step: pos_k = pos_{k−1} − d(pos_{k−1})·Δt_step/Δt_obs; R_k = R_0(pos_k)
    (bilinear; NaN if any neighbour is NaN or the trajectory leaves the domain).
    Optical flow is an apparent-motion estimate, not storm physics; growth and decay are not
    modelled.

Point products (at the location, centre cell):
    intensity series; neighbourhood (radius 3 km) max and exceedance fraction for a threshold
    (a *spatial* fraction — a heuristic, not a calibrated probability); arrival time = first
    lead with centre intensity ≥ threshold; spatial quantiles (10/50/90 %) in the neighbourhood;
    coverage (finite fraction within 10 km). STEPS (Model C) gives ensemble quantiles and
    exceedance frequencies over members instead.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .grid import MetricFrame

NEIGHBOURHOOD_KM = 3.0
COVERAGE_KM = 10.0


class NowcastUnavailable(Exception):
    pass


def ensemble_mean(members: np.ndarray, min_fraction: float = 0.5) -> np.ndarray:
    """Mean over members that have data; NaN where fewer than `min_fraction` of members do.
    (pySTEPS leaves NaN where a member's trajectory comes from outside the radar domain.)"""
    finite = np.isfinite(members)
    count = finite.sum(axis=0)
    total = np.where(finite, members, 0.0).sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = total / count
    mean[count < max(1, int(np.ceil(min_fraction * members.shape[0])))] = np.nan
    return mean.astype(np.float32)


@dataclass
class Motion:
    dx: np.ndarray  # cells per observation interval, +east
    dy: np.ndarray  # cells per interval, +south (row direction)
    interval_s: float
    resolution_m: float
    mean_speed_ms: float = 0.0
    mean_direction_deg: float | None = None  # direction the rain moves *toward*, degrees from north
    pairs: int = 0

    def velocity(self) -> tuple[np.ndarray, np.ndarray]:
        """(u east, v north) in m/s."""
        f = self.resolution_m / self.interval_s
        return self.dx * f, -self.dy * f


@dataclass
class Nowcast:
    method: str
    init_epoch: int
    step_s: int
    leads_min: list[int]
    grids: np.ndarray  # (steps, n, n) or (members, steps, n, n) for ensembles
    resolution_m: float
    members: int = 1
    motion: Motion | None = None
    meta: dict[str, Any] = field(default_factory=dict)


def _intensity_image(r: np.ndarray) -> np.ndarray:
    v = np.nan_to_num(r, nan=0.0)
    return np.clip(255 * np.log1p(v) / np.log1p(50.0), 0, 255).astype(np.uint8)


def estimate_motion(frames: list[MetricFrame]) -> Motion:
    import cv2

    if len(frames) < 2:
        raise NowcastUnavailable("optical flow needs at least two frames")
    frames = sorted(frames, key=lambda f: f.valid_epoch)
    res = frames[-1].resolution_m
    intervals = [b.valid_epoch - a.valid_epoch for a, b in zip(frames, frames[1:])]
    if min(intervals) <= 0:
        raise NowcastUnavailable("frames must be strictly chronological")
    dt = float(np.median(intervals))
    flows, shifts = [], []
    win = None
    for a, b in zip(frames, frames[1:]):
        ia, ib = _intensity_image(a.values), _intensity_image(b.values)
        scale = dt / (b.valid_epoch - a.valid_epoch)  # normalise to the median interval
        if win is None:
            win = cv2.createHanningWindow(ia.shape[::-1], cv2.CV_32F)
        (sx, sy), response = cv2.phaseCorrelate(ia.astype(np.float32), ib.astype(np.float32), win)
        init = np.zeros(ia.shape + (2,), np.float32)
        flags = cv2.OPTFLOW_FARNEBACK_GAUSSIAN
        if response > 0.05:
            shifts.append((sx * scale, sy * scale))
            init[..., 0], init[..., 1] = sx, sy  # seed Farnebäck with the global shift
            flags |= cv2.OPTFLOW_USE_INITIAL_FLOW
        f = cv2.calcOpticalFlowFarneback(ia, ib, init, 0.5, 5, 31, 5, 7, 1.5, flags)
        ga = cv2.GaussianBlur(np.nan_to_num(a.values, nan=0.0), (0, 0), 3)
        gb = cv2.GaussianBlur(np.nan_to_num(b.values, nan=0.0), (0, 0), 3)
        conf = np.clip(np.minimum(ga, gb) / 1.0, 0, 1)[..., None]  # flow is observable only where both frames have rain
        flows.append((f * scale, conf))
    rain = np.nan_to_num(frames[-1].values, nan=0.0)
    if shifts:  # domain-mean motion from phase correlation (robust for large displacements)
        mx, my = float(np.median([x for x, _ in shifts])), float(np.median([y for _, y in shifts]))
    else:
        wsum = sum(c.sum() for _, c in flows)
        if wsum > 1e-6:
            mx = float(sum((f[..., 0:1] * c).sum() for f, c in flows) / wsum)
            my = float(sum((f[..., 1:2] * c).sum() for f, c in flows) / wsum)
        else:
            mx = my = 0.0
    mean = np.array([mx, my], np.float32)
    blended = np.mean([c * f + (1 - c) * mean for f, c in flows], axis=0)
    dx = cv2.GaussianBlur(np.ascontiguousarray(blended[..., 0]), (0, 0), 3)
    dy = cv2.GaussianBlur(np.ascontiguousarray(blended[..., 1]), (0, 0), 3)
    f = res / dt
    speed = float(np.hypot(mx * f, my * f))
    direction = float((np.degrees(np.arctan2(mx, -my)) + 360) % 360) if speed > 0.05 else None
    return Motion(dx.astype(np.float32), dy.astype(np.float32), dt, res, speed, direction, len(flows))


def _remap(img: np.ndarray, map_x: np.ndarray, map_y: np.ndarray) -> np.ndarray:
    import cv2

    nan = ~np.isfinite(img)
    vals = cv2.remap(np.nan_to_num(img, nan=0.0).astype(np.float32), map_x, map_y, cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    mask = cv2.remap(nan.astype(np.float32), map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=1)
    vals[mask > 1e-3] = np.nan
    return vals


def advect(frame: MetricFrame, motion: Motion, steps: int, step_s: int) -> np.ndarray:
    import cv2

    n = frame.size
    cols, rows = np.meshgrid(np.arange(n, dtype=np.float32), np.arange(n, dtype=np.float32))
    px, py = cols.copy(), rows.copy()
    scale = step_s / motion.interval_s
    out = np.empty((steps, n, n), np.float32)
    for k in range(steps):
        ddx = cv2.remap(motion.dx, px, py, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        ddy = cv2.remap(motion.dy, px, py, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        px, py = px - ddx * scale, py - ddy * scale
        out[k] = _remap(frame.values, px, py)
    return out


def persistence(frames: list[MetricFrame], horizon_min: int, step_min: int) -> Nowcast:
    last = max(frames, key=lambda f: f.valid_epoch)
    steps = horizon_min // step_min
    grids = np.repeat(last.values[None], steps, axis=0)
    return Nowcast("persistence", last.valid_epoch, step_min * 60, [step_min * (k + 1) for k in range(steps)], grids, last.resolution_m)


def optical_flow(frames: list[MetricFrame], horizon_min: int, step_min: int) -> Nowcast:
    motion = estimate_motion(frames)
    last = max(frames, key=lambda f: f.valid_epoch)
    steps = horizon_min // step_min
    grids = advect(last, motion, steps, step_min * 60)
    return Nowcast("optical_flow", last.valid_epoch, step_min * 60, [step_min * (k + 1) for k in range(steps)], grids,
                   last.resolution_m, motion=motion, meta={"flow": "OpenCV Farnebäck", "pairs": motion.pairs})


def steps_ensemble(frames: list[MetricFrame], horizon_min: int, members: int, seed: int = 42) -> Nowcast:
    """pySTEPS stochastic ensemble (Model C). Timestep = observation interval."""
    try:
        from pysteps import motion as ps_motion
        from pysteps import nowcasts
        from pysteps.utils import transformation
    except Exception as exc:  # not installed / broken install
        raise NowcastUnavailable(f"pySTEPS is not available ({type(exc).__name__})") from None
    frames = sorted(frames, key=lambda f: f.valid_epoch)
    if len(frames) < 3:
        raise NowcastUnavailable("STEPS needs at least three frames")
    interval_min = int(round(np.median([b.valid_epoch - a.valid_epoch for a, b in zip(frames, frames[1:])]) / 60))
    R = np.stack([f.values for f in frames]).astype(float)
    nan_mask = ~np.isfinite(R[-1])
    if nan_mask.mean() > 0.5:
        raise NowcastUnavailable("radar coverage is below 50 % of the domain")
    R_db, _ = transformation.dB_transform(R, threshold=0.1, zerovalue=-15.0)
    R_db[~np.isfinite(R_db)] = -15.0
    V = ps_motion.get_method("lucaskanade")(R_db)
    n_steps = max(1, horizon_min // interval_min)
    import contextlib
    import io

    with contextlib.redirect_stdout(io.StringIO()):  # pySTEPS prints progress tables
        forecast = _run_steps(nowcasts, R_db, V, n_steps, members, frames, interval_min, seed)
    return _steps_result(forecast, transformation, nan_mask, frames, interval_min, n_steps, members, seed)


def _run_steps(nowcasts, R_db, V, n_steps, members, frames, interval_min, seed):
    return nowcasts.get_method("steps")(
        R_db[-3:], V, n_steps, n_ens_members=members, n_cascade_levels=6, precip_thr=-10.0,
        kmperpixel=frames[-1].resolution_m / 1000, timestep=interval_min, noise_method="nonparametric",
        vel_pert_method="bps", mask_method="incremental", seed=seed, num_workers=1,
    )


def _steps_result(forecast, transformation, nan_mask, frames, interval_min, n_steps, members, seed):
    out = transformation.dB_transform(forecast, threshold=-10.0, inverse=True)[0].astype(np.float32)
    out[:, :, nan_mask] = np.nan  # no coverage at init stays unknown
    return Nowcast("steps", frames[-1].valid_epoch, interval_min * 60, [interval_min * (k + 1) for k in range(n_steps)],
                   out, frames[-1].resolution_m, members=members,
                   meta={"library": "pySTEPS", "motion": "Lucas–Kanade", "cascade_levels": 6, "seed": seed})


# ── Point products ─────────────────────────────────────────────────────────


def _disk(n: int, res_m: float, radius_km: float) -> np.ndarray:
    c = n // 2
    yy, xx = np.mgrid[:n, :n]
    return np.hypot(yy - c, xx - c) * res_m <= radius_km * 1000


def point_summary(nc: Nowcast, threshold: float) -> dict[str, Any]:
    n = nc.grids.shape[-1]
    c = n // 2
    hood = _disk(n, nc.resolution_m, NEIGHBOURHOOD_KM)
    cov = _disk(n, nc.resolution_m, COVERAGE_KM)
    leads = []
    arrival = None
    for k, lead in enumerate(nc.leads_min):
        if nc.members > 1:
            g = nc.grids[:, k]  # (members, n, n)
            pt = g[:, c, c]
            finite = pt[np.isfinite(pt)]
            entry = {"lead_min": lead, "valid_epoch": nc.init_epoch + lead * 60,
                     "mean_mmh": round(float(finite.mean()), 3) if finite.size else None,
                     "quantiles_mmh": [round(float(q), 3) for q in np.quantile(finite, [0.1, 0.5, 0.9])] if finite.size else None,
                     "exceedance": round(float((finite >= threshold).mean()), 3) if finite.size else None,
                     "exceedance_kind": "fraction of ensemble members",
                     "coverage": round(float(np.isfinite(g[:, cov]).mean()), 3)}
            if arrival is None and finite.size and np.median(finite) >= threshold:
                arrival = lead
        else:
            g = nc.grids[k]
            vals = g[hood]
            finite = vals[np.isfinite(vals)]
            pt = g[c, c]
            entry = {"lead_min": lead, "valid_epoch": nc.init_epoch + lead * 60,
                     "mean_mmh": None if not np.isfinite(pt) else round(float(pt), 3),
                     "neighbourhood_max_mmh": round(float(finite.max()), 3) if finite.size else None,
                     "quantiles_mmh": [round(float(q), 3) for q in np.quantile(finite, [0.1, 0.5, 0.9])] if finite.size else None,
                     "exceedance": round(float((finite >= threshold).mean()), 3) if finite.size else None,
                     "exceedance_kind": f"fraction of cells within {NEIGHBOURHOOD_KM:g} km (heuristic, not calibrated)",
                     "coverage": round(float(np.isfinite(g[cov]).mean()), 3)}
            if arrival is None and np.isfinite(pt) and pt >= threshold:
                arrival = lead
        leads.append(entry)
    return {"method": nc.method, "init_epoch": nc.init_epoch, "horizon_min": nc.leads_min[-1] if nc.leads_min else 0,
            "step_min": nc.step_s // 60, "members": nc.members, "threshold_mmh": threshold,
            "arrival_min": arrival, "series": leads, "meta": nc.meta}


def window_risk(nc: Nowcast, start_epoch: int, end_epoch: int, threshold: float) -> dict[str, Any] | None:
    """Radar risk features for a window that lies (partly) inside the nowcast horizon."""
    summary_leads = [(k, nc.init_epoch + lead * 60) for k, lead in enumerate(nc.leads_min)]
    idx = [k for k, t in summary_leads if start_epoch - nc.step_s / 2 <= t <= end_epoch + nc.step_s / 2]
    if not idx:
        return None
    n = nc.grids.shape[-1]
    c = n // 2
    hood = _disk(n, nc.resolution_m, NEIGHBOURHOOD_KM)
    if nc.members > 1:
        pts = nc.grids[:, idx, c, c]  # (members, steps)
        ok = np.isfinite(pts).all(axis=1)
        if not ok.any():
            return {"radar_missing": 1.0}
        wet = (np.nan_to_num(pts[ok], nan=0) >= threshold).any(axis=1)
        return {"radar_p_rain": float(wet.mean()), "radar_max_mmh": float(np.nanmax(pts[ok])), "radar_missing": 0.0,
                "radar_kind": "ensemble"}
    sub = nc.grids[idx][:, hood]
    if not np.isfinite(sub).all(axis=1).any():
        return {"radar_missing": 1.0}
    frac = [float((v[np.isfinite(v)] >= threshold).mean()) for v in sub if np.isfinite(v).any()]
    return {"radar_p_rain": max(frac), "radar_max_mmh": float(np.nanmax(sub)), "radar_missing": 0.0, "radar_kind": "neighbourhood"}
