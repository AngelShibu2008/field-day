"""Open-Meteo ensemble forecasts → coherent weather scenarios.

Endpoint (verified 2026-11-24): GET https://ensemble-api.open-meteo.com/v1/ensemble with
`hourly=temperature_2m,apparent_temperature,precipitation,wind_speed_10m,wind_gusts_10m`,
`models=gfs025`, `timeformat=unixtime`. The response has one key per variable for the control
run and `<var>_memberNN` for each perturbed member. Data: Open-Meteo (CC BY 4.0), attribution
shown in the app; the free API is for non-commercial use and rate-limited.

Each member is kept as one whole trajectory (all variables, all hours) — one scenario. Members
of an ensemble are exchangeable, so each gets probability 1/M (the ensemble's own assumption;
nothing is invented). Missing values stay missing (`None`) and are never read as "no rain".
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import EnsembleSnapshot, Location, as_utc

log = logging.getLogger(__name__)

VARIABLES = {
    "temperature_2m": "temp_c",
    "apparent_temperature": "feelslike_c",
    "precipitation": "precip_mm",  # sum over the preceding hour
    "wind_speed_10m": "wind_kph",
    "wind_gusts_10m": "gust_kph",
}
ATTRIBUTION = "Ensemble weather data by Open-Meteo.com (CC BY 4.0)"

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Test seam: inject an httpx.MockTransport (tests never reach the real API)."""
    global _transport
    _transport = transport


class EnsembleUnavailable(Exception):
    pass


# Open-Meteo domain names for the static metadata endpoint (run initialisation time).
META_DOMAINS = {"gfs025": "ncep_gefs025", "gfs05": "ncep_gefs05", "icon_seamless": "dwd_icon_eps",
                "ecmwf_ifs025": "ecmwf_ifs025"}
CONTROL_ID = "control"


@dataclass
class EnsembleForecast:
    """Normalized ensemble: aligned member trajectories for every variable.

    Interpretation of the unnumbered series (e.g. `temperature_2m`): the documentation lists 31
    members for GFS025 and the response has one unnumbered + 30 numbered series. On 2026-11-24
    the unnumbered series differed from the mean of the 30 numbered members by 0.55 °C on
    average (max 2 °C, always inside the member range), so it is a member (the control run,
    id "control"), not an ensemble mean. GEFS native resolution is 3-hourly
    (`temporal_resolution_seconds` = 10800 in the model metadata); hourly values are
    interpolated by the provider.
    """

    model: str
    times: list[int]  # epoch seconds (UTC), strictly increasing
    members: dict[str, list[list[float | None]]]  # var → [member][hour] trajectories
    member_ids: list[str] = field(default_factory=list)
    units: dict[str, str] = field(default_factory=dict)
    provider: str = "open-meteo"
    issued_at: int | None = None  # model run initialisation time (epoch), when available
    retrieved_at: str | None = None
    location: dict[str, Any] = field(default_factory=dict)
    native_resolution_seconds: int | None = None
    dropped_members: list[dict[str, Any]] = field(default_factory=list)
    snapshot_id: int | None = None

    @property
    def size(self) -> int:
        return len(self.member_ids) if self.member_ids else (len(next(iter(self.members.values()))) if self.members else 0)

    def missing(self) -> dict[str, list[int]]:
        """Count of missing hourly values per variable and member (missing-value indicators)."""
        return {v: [sum(x is None for x in row) for row in rows] for v, rows in self.members.items()}

    def as_json(self) -> dict[str, Any]:
        return {"model": self.model, "provider": self.provider, "times": self.times, "members": self.members,
                "member_ids": self.member_ids, "units": self.units, "issued_at": self.issued_at,
                "retrieved_at": self.retrieved_at, "location": self.location,
                "native_resolution_seconds": self.native_resolution_seconds, "dropped_members": self.dropped_members}

    def metadata(self) -> dict[str, Any]:
        return {"provider": self.provider, "model": self.model, "members": self.size, "member_ids": self.member_ids,
                "issued_at": self.issued_at, "retrieved_at": self.retrieved_at, "units": self.units,
                "native_resolution_seconds": self.native_resolution_seconds, "dropped_members": self.dropped_members,
                "location": self.location, "first_valid": self.times[0] if self.times else None,
                "last_valid": self.times[-1] if self.times else None, "attribution": ATTRIBUTION}


Ensemble = EnsembleForecast  # backward-compatible name


def parse(payload: dict[str, Any], model: str) -> EnsembleForecast:
    """Validate and normalize an Open-Meteo ensemble response.

    Member identity is preserved across variables: a member missing from any required variable
    is dropped from all variables (and recorded), so column w is the same member everywhere.
    """
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict) or "time" not in hourly:
        raise EnsembleUnavailable("Ensemble response has no hourly data")
    times = [int(t) for t in hourly["time"]]
    if len(set(times)) != len(times) or times != sorted(times):
        raise EnsembleUnavailable("Ensemble timestamps are not strictly increasing")
    per_var: dict[str, dict[str, list[float | None]]] = {}
    for api_name, name in VARIABLES.items():
        series: dict[str, list[float | None]] = {}
        for k, v in hourly.items():
            if k == api_name:
                mid = CONTROL_ID
            elif k.startswith(api_name + "_member") and k[len(api_name) + 7:].isdigit():
                mid = f"member{int(k[len(api_name) + 7:]):02d}"
            else:
                continue
            if isinstance(v, list) and len(v) == len(times):
                series[mid] = [None if x is None else float(x) for x in v]
        if not series:
            raise EnsembleUnavailable(f"Ensemble response is missing {api_name}")
        per_var[name] = series
    all_ids = set().union(*(set(s) for s in per_var.values()))
    common = set.intersection(*(set(s) for s in per_var.values()))
    dropped = [{"member": m, "reason": "missing from " + ", ".join(v for v, s in per_var.items() if m not in s)}
               for m in sorted(all_ids - common)]
    for m in sorted(common):  # a member with no values at all for a variable is unusable
        empty = [v for v, s in per_var.items() if all(x is None for x in s[m])]
        if empty:
            common.discard(m)
            dropped.append({"member": m, "reason": "no values for " + ", ".join(empty)})
    if not common:
        raise EnsembleUnavailable("No ensemble member has every required variable")
    ids = sorted(common, key=lambda m: (m != CONTROL_ID, m))
    units = {VARIABLES[k]: v for k, v in (payload.get("hourly_units") or {}).items() if k in VARIABLES}
    loc = {k: payload.get(k) for k in ("latitude", "longitude", "elevation", "timezone") if k in payload}
    return EnsembleForecast(model, times, {v: [s[m] for m in ids] for v, s in per_var.items()}, ids, units,
                            location=loc, dropped_members=dropped)


def fetch_metadata(model: str) -> dict[str, Any]:
    domain = META_DOMAINS.get(model)
    if not domain:
        return {}
    base = get_settings().ensemble_api_url.split("/v1/")[0]
    try:
        with httpx.Client(timeout=5, transport=_transport) as client:
            r = client.get(f"{base}/data/{domain}/static/meta.json")
        return r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return {}


def fetch(lat: float, lon: float, days: int) -> Ensemble:
    s = get_settings()
    params = {
        "latitude": round(lat, 4), "longitude": round(lon, 4), "hourly": ",".join(VARIABLES),
        "models": s.ensemble_model, "forecast_days": max(1, min(days, 16)), "timeformat": "unixtime",
        "timezone": "GMT", "wind_speed_unit": "kmh",
    }
    try:
        with httpx.Client(timeout=s.ensemble_timeout_seconds, transport=_transport) as client:
            for attempt in range(3):
                r = client.get(s.ensemble_api_url, params=params)
                if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(min(float(r.headers.get("retry-after") or 2**attempt), 5))
                    continue
                break
    except httpx.HTTPError as exc:
        raise EnsembleUnavailable(f"Ensemble provider unreachable ({type(exc).__name__})") from None
    if r.status_code != 200:
        raise EnsembleUnavailable(f"Ensemble provider returned {r.status_code}")
    ens = parse(r.json(), s.ensemble_model)
    meta = fetch_metadata(s.ensemble_model)
    if isinstance(meta.get("last_run_initialisation_time"), int):
        ens.issued_at = meta["last_run_initialisation_time"]
    if isinstance(meta.get("temporal_resolution_seconds"), int):
        ens.native_resolution_seconds = meta["temporal_resolution_seconds"]
    ens.location.setdefault("requested", {"latitude": round(lat, 4), "longitude": round(lon, 4)})
    return ens


def _store(db: Session, location: Location, ens: Ensemble) -> EnsembleSnapshot:
    s = get_settings()
    folder = Path(s.data_dir) / "ensembles"
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    ens.retrieved_at = now.isoformat()
    path = folder / f"loc{location.id}_{ens.model}_{int(now.timestamp())}.json"
    path.write_text(json.dumps(ens.as_json()))
    row = EnsembleSnapshot(location_id=location.id, model=ens.model, members=ens.size, hours=len(ens.times),
                           first_epoch=ens.times[0], last_epoch=ens.times[-1], path=str(path), retrieved_at=now)
    db.add(row)
    db.flush()
    ens.snapshot_id = row.id
    return row


def load(row: EnsembleSnapshot) -> Ensemble | None:
    try:
        data = json.loads(Path(row.path).read_text())
    except (OSError, ValueError):
        return None
    return EnsembleForecast(
        data["model"], data["times"], data["members"], data.get("member_ids") or [f"m{i}" for i in range(len(next(iter(data["members"].values()))))],
        data.get("units", {}), data.get("provider", "open-meteo"), data.get("issued_at"), data.get("retrieved_at"),
        data.get("location", {}), data.get("native_resolution_seconds"), data.get("dropped_members", []), row.id)


def get(db: Session, location: Location, days: int, force_refresh: bool = False) -> Ensemble | None:
    """Cached ensemble for a location, or None when disabled/unavailable (callers fall back)."""
    s = get_settings()
    if not s.ensemble_forecast_enabled:
        return None
    if not force_refresh:
        row = db.scalar(select(EnsembleSnapshot).where(
            EnsembleSnapshot.location_id == location.id, EnsembleSnapshot.model == s.ensemble_model,
        ).order_by(EnsembleSnapshot.id.desc()).limit(1))
        if row and as_utc(row.retrieved_at) > datetime.now(timezone.utc) - timedelta(seconds=s.ensemble_cache_ttl_seconds):
            cached = load(row)
            if cached is not None:
                return cached
    try:
        ens = fetch(location.lat, location.lon, days)
    except EnsembleUnavailable as exc:
        log.warning("Ensemble unavailable: %s", exc)
        return None
    _store(db, location, ens)
    return ens


def by_id(db: Session, snapshot_id: int | None) -> Ensemble | None:
    if snapshot_id is None:
        return None
    row = db.get(EnsembleSnapshot, snapshot_id)
    return load(row) if row else None
