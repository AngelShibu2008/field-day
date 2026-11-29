"""Radar providers. The scheduling engine only sees `RadarProvider.frames(...)`.

MRMSProvider (production): lists https://mrms.ncep.noaa.gov/2D/<product>/ (directory index of
`MRMS_<product>_00.00_YYYYMMDD-HHMMSS.grib2.gz`, verified 2026-11-24), picks the latest file and
earlier files spaced RADAR_FRAME_INTERVAL_MINUTES apart, downloads each file once (raw cache),
decodes with ecCodes, crops and reprojects around the location, and stores the frame (.npz +
`radar_frames` row). Already-processed timestamps are never downloaded again.

FixtureRadarProvider (tests only, clearly labelled): returns frames it was given.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

import httpx
import numpy as np
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...config import get_settings
from ...models import Location, RadarFrame
from .grid import MetricFrame, RadarDecodeError, crop, decode_grib2, reproject

log = logging.getLogger(__name__)
NAME = re.compile(r'href="(MRMS_(?P<product>[A-Za-z0-9_]+)_00\.00_(?P<d>\d{8})-(?P<t>\d{6})\.grib2\.gz)"')
CONUS = (20.0, 55.0, -130.0, -60.0)  # lat min, lat max, lon min, lon max of the MRMS CONUS grid


class RadarUnavailable(Exception):
    pass


_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def _location_lock(location_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(location_id, threading.Lock())


class RadarProvider(Protocol):
    name: str

    def frames(self, db: Session, location: Location) -> list[MetricFrame]: ...


def _frame_dir() -> Path:
    d = Path(get_settings().data_dir) / "radar" / "frames"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_frame(db: Session, location: Location, frame: MetricFrame, provider: str, product: str, source: str) -> RadarFrame:
    path = _frame_dir() / f"loc{location.id}_{product}_{frame.valid_epoch}.npz"
    np.savez_compressed(path, values=frame.values, resolution_m=frame.resolution_m, center=np.array(frame.center))
    finite = frame.values[np.isfinite(frame.values)]
    row = RadarFrame(location_id=location.id, provider=provider, product=product, valid_epoch=frame.valid_epoch,
                     source_file=source, path=str(path), resolution_m=frame.resolution_m, shape=list(frame.values.shape),
                     coverage=frame.coverage(), max_mmh=float(finite.max()) if finite.size else None, point_mmh=frame.point())
    db.add(row)
    db.flush()
    return row


def load_frame(row: RadarFrame) -> MetricFrame | None:
    try:
        with np.load(row.path) as z:
            return MetricFrame(z["values"], float(z["resolution_m"]), tuple(z["center"].tolist()), row.valid_epoch, row.source_file)
    except (OSError, KeyError, ValueError):
        return None


class MRMSProvider:
    name = "mrms"

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.transport = transport

    def _client(self) -> httpx.Client:
        s = get_settings()
        return httpx.Client(timeout=s.radar_timeout_seconds, transport=self.transport, follow_redirects=True,
                            headers={"User-Agent": "sunpocket-radar/0.1 (weather-aware exercise planner)"})

    def list_files(self) -> list[tuple[int, str]]:
        s = get_settings()
        url = f"{s.mrms_root}/{s.radar_product}/"
        try:
            with self._client() as c:
                r = c.get(url)
        except httpx.HTTPError as exc:
            raise RadarUnavailable(f"MRMS listing unreachable ({type(exc).__name__})") from None
        if r.status_code != 200:
            raise RadarUnavailable(f"MRMS listing returned {r.status_code}")
        out = []
        for m in NAME.finditer(r.text):
            if m["product"] != s.radar_product:
                continue
            t = datetime.strptime(m["d"] + m["t"], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            out.append((int(t.timestamp()), m.group(1)))
        if not out:
            raise RadarUnavailable("MRMS listing has no files")
        return sorted(set(out))

    def select(self, files: list[tuple[int, str]]) -> list[tuple[int, str]]:
        """Latest file, then files closest to latest − k·interval (within ±interval/2)."""
        s = get_settings()
        latest = files[-1][0]
        step = s.radar_frame_interval_minutes * 60
        chosen = [files[-1]]
        for k in range(1, s.radar_frame_count):
            target = latest - k * step
            best = min(files, key=lambda f: abs(f[0] - target))
            if abs(best[0] - target) <= step / 2 and best not in chosen:
                chosen.append(best)
        return sorted(chosen)

    def download(self, name: str) -> Path:
        s = get_settings()
        raw = Path(s.data_dir) / "radar" / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        path = raw / name
        if path.exists() and path.stat().st_size > 0:
            return path
        try:
            with self._client() as c:
                r = c.get(f"{s.mrms_root}/{s.radar_product}/{name}")
        except httpx.HTTPError as exc:
            raise RadarUnavailable(f"MRMS download failed ({type(exc).__name__})") from None
        if r.status_code != 200:
            raise RadarUnavailable(f"MRMS download returned {r.status_code}")
        path.write_bytes(r.content)
        for old in sorted(raw.glob("MRMS_*.grib2.gz"))[:-4 * s.radar_frame_count]:  # bound the raw cache
            old.unlink(missing_ok=True)
        return path

    def frames(self, db: Session, location: Location) -> list[MetricFrame]:
        # Parallel requests (the radar screen loads several views at once) must not ingest the
        # same file twice: one ingestion per location at a time.
        with _location_lock(location.id):
            return self._frames(db, location)

    def _frames(self, db: Session, location: Location) -> list[MetricFrame]:
        s = get_settings()
        if not (CONUS[0] <= location.lat <= CONUS[1] and CONUS[2] <= location.lon <= CONUS[3]):
            raise RadarUnavailable("This location is outside NOAA MRMS coverage (contiguous US).")
        files = self.list_files()
        age_min = (datetime.now(timezone.utc).timestamp() - files[-1][0]) / 60
        if age_min > s.radar_max_age_minutes:
            raise RadarUnavailable(f"The newest MRMS file is {age_min:.0f} minutes old.")
        out: list[MetricFrame] = []
        for epoch, name in self.select(files):
            row = db.scalar(select(RadarFrame).where(RadarFrame.location_id == location.id,
                                                     RadarFrame.product == s.radar_product, RadarFrame.valid_epoch == epoch))
            frame = load_frame(row) if row else None
            if frame is None:
                try:
                    grid = decode_grib2(self.download(name))
                except RadarDecodeError as exc:
                    log.warning("Skipping MRMS file %s: %s", name, exc)
                    continue
                half = s.radar_domain_km / 2
                frame = reproject(crop(grid, location.lat, location.lon, half + 5), location.lat, location.lon, half,
                                  s.radar_resolution_km * 1000)
                frame.source = name
                if row is not None:
                    db.delete(row)
                    db.flush()
                try:
                    save_frame(db, location, frame, self.name, s.radar_product, name)
                except IntegrityError:  # stored meanwhile by another process: keep theirs
                    db.rollback()
            out.append(frame)
        db.commit()
        if not out:
            raise RadarUnavailable("No MRMS frame could be decoded")
        return out


class FixtureRadarProvider:
    """FIXTURE radar for automated tests. Never used in production."""

    name = "fixture"

    def __init__(self, frames: list[MetricFrame] | None = None, error: str | None = None):
        self._frames, self.error = frames or [], error

    def frames(self, db: Session, location: Location) -> list[MetricFrame]:
        if self.error:
            raise RadarUnavailable(self.error)
        return list(self._frames)


_provider: RadarProvider | None = None


def set_provider(p: RadarProvider | None) -> None:
    global _provider
    _provider = p


def get_provider() -> RadarProvider:
    if _provider is not None:
        return _provider
    s = get_settings()
    if not s.radar_enabled or s.radar_provider.lower() in ("none", "off", "disabled"):
        return FixtureRadarProvider(error="Radar is turned off (RADAR_PROVIDER / RADAR_ENABLED).")
    return MRMSProvider()
