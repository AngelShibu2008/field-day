"""Historical radar nowcast evaluation on ARCHIVED NOAA MRMS PrecipRate (real data).

    python -m backend.evaluation.radar_eval --lat 47.61 --lon -122.33 \
        --start 2026-11-24T16:00 --hours 3 --methods persistence,optical_flow,steps

Archive (verified 2026-11-24): https://noaa-mrms-pds.s3.amazonaws.com/CONUS/PrecipRate_00.00/
YYYYMMDD/MRMS_PrecipRate_00.00_YYYYMMDD-HHMMSS.grib2.gz (2-minute files, NOAA Open Data
Dissemination on AWS). Frames are taken every STEP minutes, cropped and reprojected exactly as in
production. For every initialisation time with enough history, each method forecasts the next
HORIZON minutes from the frames up to that time only (no future data), and the forecast is
compared with the observed frame at the same valid time. All methods are scored on the SAME
cells: those observed and predicted by every method at that lead (pySTEPS leaves NaN where a
member's trajectory starts outside the domain; the ensemble mean needs ≥ 50 % of members).

Metrics per method and lead time:
    MAE, RMSE (mm/h); for thresholds 0.5 and 2 mm/h: POD, FAR, CSI (pooled contingency table);
    Brier score of P(R ≥ 0.5) — the deterministic methods' probability is the 3 km neighbourhood
    fraction (a heuristic), STEPS uses the fraction of ensemble members;
    arrival-time error at the location (forecast vs observed first exceedance, minutes).
Results are labelled with the location, period and number of cases; nothing is extrapolated.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np

from ..config import get_settings
from ..services.radar import nowcast as nc
from ..services.radar.grid import MetricFrame, crop, decode_grib2, reproject

ARCHIVE = "https://noaa-mrms-pds.s3.amazonaws.com/CONUS/PrecipRate_00.00"
THRESHOLDS = (0.5, 2.0)


def _neigh_fraction(grid: np.ndarray, thr: float, res_m: float, radius_km: float = 3.0) -> np.ndarray:
    import cv2

    r = max(1, int(round(radius_km * 1000 / res_m)))
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1)).astype(np.float32)
    k /= k.sum()
    wet = np.nan_to_num((grid >= thr).astype(np.float32))
    return cv2.filter2D(wet, -1, k, borderType=cv2.BORDER_CONSTANT)


def _arrival(series: list[float | None], leads: list[int], thr: float) -> int | None:
    for v, lead in zip(series, leads):
        if v is not None and v >= thr:
            return lead
    return None


def evaluate_sequence(frames: list[MetricFrame], horizon_min: int, methods: list[str], ens_members: int = 20,
                      min_history: int = 3) -> dict[str, Any]:
    """Score every method on every initialisation time of a chronological frame sequence."""
    frames = sorted(frames, key=lambda f: f.valid_epoch)
    by_t = {f.valid_epoch: f for f in frames}
    step = int(np.median(np.diff([f.valid_epoch for f in frames]))) if len(frames) > 1 else 600
    acc: dict[str, dict[int, dict[str, Any]]] = {m: {} for m in methods}
    arrival_err: dict[str, list[float]] = {m: [] for m in methods}
    unavailable: dict[str, str] = {}
    cases = 0
    for i in range(min_history - 1, len(frames)):
        init = frames[i].valid_epoch
        future = [by_t.get(init + k * step) for k in range(1, horizon_min * 60 // step + 1)]
        if not any(f is not None for f in future):
            continue
        hist = frames[max(0, i - (min_history - 1)): i + 1]
        cases += 1
        n = frames[i].size
        c = n // 2
        obs_series = [None if f is None or not np.isfinite(f.values[c, c]) else float(f.values[c, c]) for f in future]
        obs_leads = [k * step // 60 for k in range(1, len(future) + 1)]
        obs_arrival = _arrival(obs_series, obs_leads, THRESHOLDS[0])
        forecasts = {}
        for m in methods:
            if m in unavailable:
                continue
            try:
                if m == "persistence":
                    forecasts[m] = nc.persistence(hist, horizon_min, step // 60)
                elif m == "optical_flow":
                    forecasts[m] = nc.optical_flow(hist, horizon_min, step // 60)
                elif m == "steps":
                    forecasts[m] = nc.steps_ensemble(hist, horizon_min, ens_members, seed=24)
                else:
                    raise nc.NowcastUnavailable(f"unknown method {m}")
            except nc.NowcastUnavailable as exc:
                if m == "steps" and "pySTEPS is not available" in str(exc):
                    unavailable[m] = str(exc)
        if not forecasts:
            continue
        # Every method is scored on the SAME cells: observed and predicted by all methods.
        common_leads = sorted(set.intersection(*(set(f.leads_min) for f in forecasts.values())))
        preds: dict[str, dict[int, tuple]] = {m: {} for m in forecasts}
        for m, fc in forecasts.items():
            for k, lead in enumerate(fc.leads_min):
                ens = fc.grids[:, k] if fc.members > 1 else None
                pred = nc.ensemble_mean(ens) if ens is not None else fc.grids[k]
                preds[m][lead] = (pred, ens)
        for lead in common_leads:
            obs = by_t.get(init + lead * 60)
            if obs is None:
                continue
            mask = np.isfinite(obs.values)
            for m in forecasts:
                mask &= np.isfinite(preds[m][lead][0])
            if mask.sum() == 0:
                continue
            o = (obs.values >= THRESHOLDS[0]).astype(float)
            for m, fc in forecasts.items():
                pred, ens = preds[m][lead]
                d = acc[m].setdefault(lead, {"n": 0, "abs": 0.0, "sq": 0.0, "brier": 0.0,
                                             **{f"ct{t}": [0, 0, 0] for t in THRESHOLDS}})  # hits, misses, false alarms
                err = pred[mask] - obs.values[mask]
                d["n"] += int(mask.sum())
                d["abs"] += float(np.abs(err).sum())
                d["sq"] += float((err ** 2).sum())
                if ens is not None:
                    fin = np.isfinite(ens)
                    prob = ((np.nan_to_num(ens) >= THRESHOLDS[0]) & fin).sum(axis=0) / np.maximum(fin.sum(axis=0), 1)
                else:
                    prob = _neigh_fraction(pred, THRESHOLDS[0], fc.resolution_m)
                d["brier"] += float(((prob[mask] - o[mask]) ** 2).sum())
                for t in THRESHOLDS:
                    f_, o_ = pred[mask] >= t, obs.values[mask] >= t
                    d[f"ct{t}"][0] += int((f_ & o_).sum())
                    d[f"ct{t}"][1] += int((~f_ & o_).sum())
                    d[f"ct{t}"][2] += int((f_ & ~o_).sum())
        for m, fc in forecasts.items():
            series = [None if not np.isfinite(preds[m][lead][0][c, c]) else float(preds[m][lead][0][c, c]) for lead in fc.leads_min]
            fc_arrival = _arrival(series, fc.leads_min, THRESHOLDS[0])
            if obs_arrival is not None or fc_arrival is not None:
                if obs_arrival is not None and fc_arrival is not None:
                    arrival_err[m].append(fc_arrival - obs_arrival)
                else:
                    arrival_err[m].append(float("nan"))  # missed or false arrival
    out: dict[str, Any] = {"cases": cases, "step_min": step // 60, "horizon_min": horizon_min, "methods": {}}
    for m in methods:
        if m in unavailable:
            out["methods"][m] = {"available": False, "reason": unavailable[m]}
            continue
        rows = []
        for lead, d in sorted(acc[m].items()):
            row = {"lead_min": lead, "cells": d["n"], "mae": round(d["abs"] / d["n"], 4), "rmse": round(math.sqrt(d["sq"] / d["n"]), 4),
                   "brier_0.5": round(d["brier"] / d["n"], 5)}
            for t in THRESHOLDS:
                h, mi, fa = d[f"ct{t}"]
                row[f"pod_{t}"] = round(h / (h + mi), 4) if h + mi else None
                row[f"far_{t}"] = round(fa / (h + fa), 4) if h + fa else None
                row[f"csi_{t}"] = round(h / (h + mi + fa), 4) if h + mi + fa else None
            rows.append(row)
        errs = arrival_err[m]
        both = [e for e in errs if not math.isnan(e)]
        out["methods"][m] = {"available": True, "by_lead": rows,
                             "arrival": {"events": len(errs), "matched": len(both),
                                         "mean_abs_error_min": round(float(np.mean(np.abs(both))), 1) if both else None,
                                         "missed_or_false": len(errs) - len(both)}}
    return out


# ── Archive fetching (real data) ───────────────────────────────────────────


def archive_frames(lat: float, lon: float, start: datetime, hours: float, step_min: int, cache: Path,
                   half_km: float | None = None, res_m: float | None = None) -> list[MetricFrame]:
    import httpx

    s = get_settings()
    half_km = half_km or s.radar_domain_km / 2
    res_m = res_m or s.radar_resolution_km * 1000
    cache.mkdir(parents=True, exist_ok=True)
    frames = []
    t = start.replace(second=0, microsecond=0, tzinfo=timezone.utc)
    t -= timedelta(minutes=t.minute % 2)
    end = t + timedelta(hours=hours)
    with httpx.Client(timeout=60, headers={"User-Agent": "sunpocket-radar-eval/0.1"}) as client:
        while t <= end:
            name = f"MRMS_PrecipRate_00.00_{t:%Y%m%d-%H%M%S}.grib2.gz"
            path = cache / name
            if not path.exists():
                r = client.get(f"{ARCHIVE}/{t:%Y%m%d}/{name}")
                if r.status_code == 200:
                    path.write_bytes(r.content)
            if path.exists():
                g = decode_grib2(path)
                mf = reproject(crop(g, lat, lon, half_km + 5), lat, lon, half_km, res_m)
                mf.source = name
                frames.append(mf)
            t += timedelta(minutes=step_min)
    return frames


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lat", type=float, required=True)
    ap.add_argument("--lon", type=float, required=True)
    ap.add_argument("--start", required=True, help="UTC, e.g. 2026-11-24T16:00")
    ap.add_argument("--hours", type=float, default=3)
    ap.add_argument("--step-min", type=int, default=10)
    ap.add_argument("--horizon", type=int, default=60)
    ap.add_argument("--methods", default="persistence,optical_flow,steps")
    ap.add_argument("--members", type=int, default=20)
    ap.add_argument("--cache", default=str(Path(get_settings().data_dir) / "radar" / "archive"))
    a = ap.parse_args()
    start = datetime.fromisoformat(a.start).replace(tzinfo=timezone.utc)
    frames = archive_frames(a.lat, a.lon, start, a.hours + a.horizon / 60, a.step_min, Path(a.cache))
    res = evaluate_sequence(frames, a.horizon, a.methods.split(","), a.members)
    print(json.dumps({"label": "REAL archived NOAA MRMS PrecipRate", "location": [a.lat, a.lon],
                      "period_utc": [start.isoformat(), (start + timedelta(hours=a.hours)).isoformat()],
                      "frames": len(frames), **res}, indent=1))


if __name__ == "__main__":
    main()
