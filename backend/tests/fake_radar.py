"""SYNTHETIC radar fixtures (GRIB2 written with ecCodes; moving Gaussian rain cells). Not real data."""

import gzip
from datetime import datetime, timezone

import numpy as np

from backend.services.radar.grid import MetricFrame


def write_grib2(values: np.ndarray, lat_first: float, lon_first_east: float, d: float, valid: datetime, gz: bool = True) -> bytes:
    import eccodes

    nj, ni = values.shape
    h = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    for k, v in [("discipline", 209), ("parameterCategory", 6), ("parameterNumber", 1), ("Ni", ni), ("Nj", nj),
                 ("latitudeOfFirstGridPointInDegrees", lat_first), ("longitudeOfFirstGridPointInDegrees", lon_first_east),
                 ("latitudeOfLastGridPointInDegrees", lat_first - (nj - 1) * d),
                 ("longitudeOfLastGridPointInDegrees", lon_first_east + (ni - 1) * d),
                 ("iDirectionIncrementInDegrees", d), ("jDirectionIncrementInDegrees", d), ("jScansPositively", 0),
                 ("dataDate", int(valid.strftime("%Y%m%d"))), ("dataTime", int(valid.strftime("%H%M")))]:
        eccodes.codes_set(h, k, v)
    eccodes.codes_set_values(h, values.astype(float).ravel())
    raw = eccodes.codes_get_message(h)
    eccodes.codes_release(h)
    return gzip.compress(raw) if gz else raw


def blob_frames(n: int = 61, res_m: float = 1000.0, start_epoch: int = 1_800_000_000, count: int = 4,
                interval_s: int = 600, velocity_ms: tuple[float, float] = (10.0, 0.0), start_cell: tuple[float, float] = (30, 10),
                peak: float = 8.0, sigma: float = 4.0, nan_box: tuple[slice, slice] | None = None) -> list[MetricFrame]:
    """A Gaussian rain cell moving at `velocity_ms` (east, north) on a metric grid."""
    frames = []
    yy, xx = np.mgrid[:n, :n]
    for k in range(count):
        shift_cells = np.array(velocity_ms) * interval_s * k / res_m
        cy, cx = start_cell[0] - shift_cells[1], start_cell[1] + shift_cells[0]
        vals = (peak * np.exp(-((yy - cy) ** 2 + (xx - cx) ** 2) / (2 * sigma**2))).astype(np.float32)
        if nan_box is not None:
            vals[nan_box] = np.nan
        frames.append(MetricFrame(vals, res_m, (39.0, -95.0), start_epoch + k * interval_s, f"fixture-{k}"))
    return frames


def now_epoch() -> int:
    return int(datetime.now(timezone.utc).timestamp()) // 60 * 60
