"""Radar grids: GRIB2 decoding (ecCodes), cropping, and reprojection to a local metric grid.

MRMS PrecipRate (verified 2026-11-24 against the decoded file and the NSSL GRIB2 table):
regular lat/lon grid, 0.01°, 7000 × 3500, first point 54.995° N / 230.005° E, scanning north to
south (jScansPositively = 0), PNG packing, discipline 209 / category 6 / parameter 1, mm/h,
−1 = missing, −3 = no coverage. Both flags become NaN; NaN is never treated as zero rain.

Reprojection: azimuthal equidistant projection centred on the location (pyproj), square grid of
`resolution_m` cells; values by bilinear interpolation of the cropped lat/lon grid, NaN wherever
any contributing source cell is NaN (no smearing of missing data into valid areas).
"""

from __future__ import annotations

import gzip
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

MISSING_FLAGS = (-1.0, -3.0)  # NSSL MRMS table: −1 missing, −3 no coverage
EXPECTED_PARAMS = {(209, 6, 1)}  # PrecipRate


class RadarDecodeError(Exception):
    pass


@dataclass
class LatLonGrid:
    """A (cropped) regular lat/lon grid, row 0 = northernmost."""

    values: np.ndarray  # float32 (rows, cols), NaN = missing / no coverage
    lat0: float  # latitude of row 0 centre
    lon0: float  # longitude of col 0 centre, −180..180
    dlat: float  # positive; rows go south
    dlon: float
    valid_epoch: int
    product: str = "PrecipRate"
    units: str = "mm/h"
    meta: dict[str, Any] = field(default_factory=dict)

    def lat_at(self, row: float) -> float:
        return self.lat0 - row * self.dlat

    def lon_at(self, col: float) -> float:
        return self.lon0 + col * self.dlon

    def bounds(self) -> list[list[float]]:
        """[[south, west], [north, east]] of cell edges (Leaflet order)."""
        r, c = self.values.shape
        return [[self.lat0 - (r - 0.5) * self.dlat, self.lon0 - 0.5 * self.dlon],
                [self.lat0 + 0.5 * self.dlat, self.lon0 + (c - 0.5) * self.dlon]]


@dataclass
class MetricFrame:
    """A frame on the local azimuthal-equidistant grid centred on the location."""

    values: np.ndarray  # float32 (n, n), row 0 = north, NaN = no data
    resolution_m: float
    center: tuple[float, float]  # (lat, lon)
    valid_epoch: int
    source: str = ""

    @property
    def size(self) -> int:
        return self.values.shape[0]

    def coverage(self) -> float:
        return float(np.isfinite(self.values).mean())

    def point(self) -> float | None:
        c = self.size // 2
        v = self.values[c, c]
        return None if not np.isfinite(v) else float(v)


def decode_grib2(path: str | Path, *, expected: set[tuple[int, int, int]] | None = EXPECTED_PARAMS) -> LatLonGrid:
    """Decode the first GRIB2 message (gzip or plain) into a full lat/lon grid."""
    import eccodes

    raw = Path(path).read_bytes()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    if raw[:4] != b"GRIB":
        raise RadarDecodeError("not a GRIB file")
    h = eccodes.codes_new_from_message(raw)
    try:
        g = lambda k: eccodes.codes_get(h, k)  # noqa: E731
        if g("gridType") != "regular_ll":
            raise RadarDecodeError(f"unsupported grid {g('gridType')}")
        param = (g("discipline"), g("parameterCategory"), g("parameterNumber"))
        if expected is not None and param not in expected:
            raise RadarDecodeError(f"unexpected parameter {param}")
        ni, nj = g("Ni"), g("Nj")
        lat_first, lon_first = g("latitudeOfFirstGridPointInDegrees"), g("longitudeOfFirstGridPointInDegrees")
        dlat, dlon = g("jDirectionIncrementInDegrees"), g("iDirectionIncrementInDegrees")
        if g("jScansPositively"):
            raise RadarDecodeError("south-to-north scanning not supported")
        date, time_ = str(g("validityDate")), int(g("validityTime"))
        valid = datetime(int(date[:4]), int(date[4:6]), int(date[6:]), time_ // 100, time_ % 100, tzinfo=timezone.utc)
        vals = eccodes.codes_get_values(h).astype(np.float32).reshape(nj, ni)
        missing = float(g("missingValue"))
    finally:
        eccodes.codes_release(h)
    vals[np.isin(vals, MISSING_FLAGS) | (vals == missing) | (vals < 0)] = np.nan
    lon0 = lon_first - 360 if lon_first > 180 else lon_first
    return LatLonGrid(vals, lat_first, lon0, dlat, dlon, int(valid.timestamp()),
                      meta={"discipline_category_parameter": list(param), "ni": ni, "nj": nj})


def crop(grid: LatLonGrid, lat: float, lon: float, half_km: float) -> LatLonGrid:
    """Sub-grid covering ±half_km (+1 cell margin) around (lat, lon)."""
    dlat_deg = half_km / 111.32 + grid.dlat
    dlon_deg = half_km / (111.32 * max(math.cos(math.radians(lat)), 0.05)) + grid.dlon
    r0 = max(int(math.floor((grid.lat0 - (lat + dlat_deg)) / grid.dlat)), 0)
    r1 = min(int(math.ceil((grid.lat0 - (lat - dlat_deg)) / grid.dlat)) + 1, grid.values.shape[0])
    c0 = max(int(math.floor(((lon - dlon_deg) - grid.lon0) / grid.dlon)), 0)
    c1 = min(int(math.ceil(((lon + dlon_deg) - grid.lon0) / grid.dlon)) + 1, grid.values.shape[1])
    if r1 <= r0 or c1 <= c0:
        raise RadarDecodeError("location is outside the radar grid")
    return LatLonGrid(grid.values[r0:r1, c0:c1].copy(), grid.lat_at(r0), grid.lon_at(c0), grid.dlat, grid.dlon,
                      grid.valid_epoch, grid.product, grid.units, {**grid.meta, "crop_rows": [r0, r1], "crop_cols": [c0, c1]})


def local_projection(lat: float, lon: float):
    from pyproj import Transformer

    crs = f"+proj=aeqd +lat_0={lat} +lon_0={lon} +datum=WGS84 +units=m +no_defs"
    to_ll = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    to_xy = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    return to_xy, to_ll


def metric_axes(half_km: float, resolution_m: float) -> np.ndarray:
    n = int(round(2 * half_km * 1000 / resolution_m)) // 2 * 2 + 1  # odd → the location is the centre cell
    return (np.arange(n) - n // 2) * resolution_m


def reproject(grid: LatLonGrid, lat: float, lon: float, half_km: float, resolution_m: float) -> MetricFrame:
    axis = metric_axes(half_km, resolution_m)
    xx, yy = np.meshgrid(axis, axis[::-1])  # row 0 = north
    _, to_ll = local_projection(lat, lon)
    lons, lats = to_ll.transform(xx, yy)
    rows = (grid.lat0 - lats) / grid.dlat
    cols = (lons - grid.lon0) / grid.dlon
    out = bilinear_nan(grid.values, rows, cols)
    return MetricFrame(out.astype(np.float32), resolution_m, (lat, lon), grid.valid_epoch)


def bilinear_nan(a: np.ndarray, rows: np.ndarray, cols: np.ndarray) -> np.ndarray:
    """Bilinear sample at fractional (row, col); NaN if outside or any neighbour is NaN."""
    r0, c0 = np.floor(rows).astype(int), np.floor(cols).astype(int)
    fr, fc = rows - r0, cols - c0
    inside = (r0 >= 0) & (c0 >= 0) & (r0 + 1 < a.shape[0]) & (c0 + 1 < a.shape[1])
    r0c, c0c = np.clip(r0, 0, a.shape[0] - 2), np.clip(c0, 0, a.shape[1] - 2)
    v00, v01 = a[r0c, c0c], a[r0c, c0c + 1]
    v10, v11 = a[r0c + 1, c0c], a[r0c + 1, c0c + 1]
    out = (v00 * (1 - fr) * (1 - fc) + v01 * (1 - fr) * fc + v10 * fr * (1 - fc) + v11 * fr * fc)
    out[~inside] = np.nan
    return out


def colorize(values: np.ndarray) -> np.ndarray:
    """RGBA image (uint8) with a standard rain-rate ramp; transparent for < 0.1 mm/h and NaN
    (no coverage is drawn as a faint grey hatch-free tint so it isn't mistaken for dry)."""
    stops = [(0.1, (165, 214, 255)), (0.5, (80, 160, 255)), (2, (40, 200, 90)), (5, (250, 220, 40)),
             (10, (250, 140, 30)), (25, (230, 40, 40)), (50, (180, 30, 160))]
    h, w = values.shape
    img = np.zeros((h, w, 4), np.uint8)
    v = np.nan_to_num(values, nan=-1)
    for thr, rgb in stops:
        m = v >= thr
        img[m, :3] = rgb
        img[m, 3] = 200
    nan = ~np.isfinite(values)
    img[nan] = (128, 128, 128, 70)
    return img


LEGEND = [{"min_mmh": 0.1, "color": "#a5d6ff"}, {"min_mmh": 0.5, "color": "#50a0ff"}, {"min_mmh": 2, "color": "#28c85a"},
          {"min_mmh": 5, "color": "#fadc28"}, {"min_mmh": 10, "color": "#fa8c1e"}, {"min_mmh": 25, "color": "#e62828"},
          {"min_mmh": 50, "color": "#b41ea0"}, {"no_coverage": True, "color": "rgba(128,128,128,0.3)"}]
