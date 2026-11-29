"""WeatherAPI.com provider and the forecast cache backed by `forecast_snapshots`.

Design:
* `WeatherAPIClient` owns HTTP concerns: timeouts, retries with exponential backoff and jitter
  (timeouts, 429, 5xx; honouring `Retry-After`), a client-side minimum request interval,
  response validation, and key redaction. The transport and sleep function are injectable,
  so tests use `httpx.MockTransport` and never touch the network.
* `normalize_forecast` keeps the fields the planner and UI use. Optional fields the provider
  may omit become `None` (callers add missing-value indicators).
* Snapshots store `issued_at` (provider's last model update) and `retrieved_at`; each hour
  carries its valid time (`time_epoch`). When the provider fails, the newest cached snapshot
  is returned and flagged `stale` instead of failing the request.
"""

import logging
import random
import threading
import time as _time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import ForecastSnapshot, Location, as_utc

log = logging.getLogger(__name__)
PROVIDER = "weatherapi"
NORMALIZATION_VERSION = 2

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class WeatherError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class WeatherAPIClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.weatherapi.com/v1",
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
        min_interval: float = 0.2,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = _time.sleep,
    ):
        self._key = api_key
        self._base = base_url.rstrip("/")
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._min_interval = min_interval
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_request = 0.0
        self._http = httpx.Client(timeout=timeout, transport=transport)

    # ── HTTP ──

    def _throttle(self) -> None:
        with self._lock:
            wait = self._last_request + self._min_interval - _time.monotonic()
            if wait > 0:
                self._sleep(wait)
            self._last_request = _time.monotonic()

    def _delay(self, attempt: int, retry_after: str | None) -> float:
        if retry_after:
            try:
                return min(float(retry_after), self._backoff_max)
            except ValueError:
                pass
        exp = min(self._backoff_base * (2**attempt), self._backoff_max)
        return exp * (0.5 + random.random() / 2)  # jitter in [0.5, 1] × exp

    def _redact(self, text: str) -> str:
        return text.replace(self._key, "***") if self._key else text

    def get(self, path: str, params: dict[str, Any]) -> Any:
        if not self._key:
            raise WeatherError("WEATHERAPI_KEY is not set. Add it to backend/.env.", 503)
        url = f"{self._base}/{path}"
        last_problem = "unknown error"
        for attempt in range(self._max_retries + 1):
            self._throttle()
            try:
                resp = self._http.get(url, params={"key": self._key, **params})
            except httpx.TimeoutException:
                last_problem = "timed out"
            except httpx.HTTPError as exc:
                # The exception text can contain the request URL, which contains the key.
                last_problem = f"unreachable ({type(exc).__name__})"
            else:
                if resp.status_code in RETRYABLE_STATUS:
                    last_problem = "rate limited" if resp.status_code == 429 else f"HTTP {resp.status_code}"
                    if attempt < self._max_retries:
                        self._sleep(self._delay(attempt, resp.headers.get("retry-after")))
                        continue
                    break
                return self._parse(resp)
            if attempt < self._max_retries:
                self._sleep(self._delay(attempt, None))
        raise WeatherError(f"Weather provider {last_problem} after {self._max_retries + 1} attempts", 502)

    def _parse(self, resp: httpx.Response) -> Any:
        try:
            data = resp.json()
        except ValueError:
            raise WeatherError(f"Weather provider returned non-JSON ({resp.status_code})") from None
        if resp.status_code != 200 or (isinstance(data, dict) and "error" in data):
            message = data.get("error", {}).get("message") if isinstance(data, dict) else None
            status = 400 if resp.status_code == 400 else 502
            raise WeatherError(self._redact(f"Weather provider error: {message or resp.status_code}"), status)
        return data

    # ── Endpoints ──

    def search(self, query: str) -> list[dict[str, Any]]:
        data = self.get("search.json", {"q": query})
        if not isinstance(data, list):
            raise WeatherError("Weather provider returned an unexpected search response")
        return data

    def forecast(self, query: str, days: int) -> dict[str, Any]:
        data = self.get("forecast.json", {"q": query, "days": days, "aqi": "no", "alerts": "no"})
        return normalize_forecast(data)

    def current(self, query: str) -> dict[str, Any]:
        data = self.get("current.json", {"q": query, "aqi": "no"})
        return normalize_current(data)


_client: WeatherAPIClient | None = None


def get_client() -> WeatherAPIClient:
    """Process-wide client (dependency-injection seam: tests call `set_client`)."""
    global _client
    if _client is None:
        s = get_settings()
        _client = WeatherAPIClient(
            s.weatherapi_key,
            s.weatherapi_base_url,
            timeout=s.weather_timeout_seconds,
            max_retries=s.weather_max_retries,
        )
    return _client


def set_client(client: WeatherAPIClient | None) -> None:
    global _client
    _client = client


# ── Normalization ──────────────────────────────────────────────────────────


def _icon_url(icon: str | None) -> str | None:
    if icon and icon.startswith("//"):
        return "https:" + icon
    return icon


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _required(h: dict[str, Any], key: str) -> float:
    value = _num(h.get(key))
    if value is None:
        raise WeatherError(f"Weather provider response is missing '{key}'")
    return value


def normalize_hour(h: dict[str, Any]) -> dict[str, Any]:
    condition = h.get("condition") or {}
    return {
        "time_epoch": int(_required(h, "time_epoch")),  # valid time (UTC epoch)
        "time": h.get("time"),  # location-local wall time "YYYY-MM-DD HH:MM"
        "temp_c": _required(h, "temp_c"),
        "feelslike_c": _required(h, "feelslike_c"),
        "chance_of_rain": int(_num(h.get("chance_of_rain")) or 0),
        "chance_of_snow": int(_num(h.get("chance_of_snow")) or 0),
        "precip_mm": _num(h.get("precip_mm")),
        "wind_kph": _required(h, "wind_kph"),
        "wind_degree": _num(h.get("wind_degree")),
        "wind_dir": h.get("wind_dir"),
        "gust_kph": _num(h.get("gust_kph")),
        "humidity": _num(h.get("humidity")),
        "uv": _num(h.get("uv")),
        "vis_km": _num(h.get("vis_km")),
        "condition_text": condition.get("text") or "Unknown",
        "condition_icon": _icon_url(condition.get("icon")),
    }


def normalize_forecast(raw: dict[str, Any]) -> dict[str, Any]:
    try:
        loc = raw["location"]
        forecast_days = raw["forecast"]["forecastday"]
        tz_id = loc["tz_id"]
    except (KeyError, TypeError):
        raise WeatherError("Weather provider returned an unexpected forecast response") from None
    current = raw.get("current") or {}
    issued = current.get("last_updated_epoch")
    days = []
    for day in forecast_days:
        astro = day.get("astro") or {}
        days.append(
            {
                "date": day["date"],
                "sunrise": astro.get("sunrise", ""),
                "sunset": astro.get("sunset", ""),
                "hours": [normalize_hour(h) for h in day.get("hour", [])],
            }
        )
    return {
        "normalization_version": NORMALIZATION_VERSION,
        "provider": PROVIDER,
        "issued_at": int(issued) if issued else None,  # provider's last update, UTC epoch
        "location": {
            "name": loc.get("name"),
            "region": loc.get("region"),
            "country": loc.get("country"),
            "lat": loc.get("lat"),
            "lon": loc.get("lon"),
            "tz_id": tz_id,
        },
        "days": days,
    }


def normalize_current(raw: dict[str, Any]) -> dict[str, Any]:
    try:
        cur = raw["current"]
    except (KeyError, TypeError):
        raise WeatherError("Weather provider returned an unexpected current-conditions response") from None
    return {
        "observed_at": int(cur["last_updated_epoch"]) if cur.get("last_updated_epoch") else None,
        "temp_c": _num(cur.get("temp_c")),
        "feelslike_c": _num(cur.get("feelslike_c")),
        "precip_mm": _num(cur.get("precip_mm")),
        "wind_kph": _num(cur.get("wind_kph")),
        "wind_degree": _num(cur.get("wind_degree")),
        "wind_dir": cur.get("wind_dir"),
        "gust_kph": _num(cur.get("gust_kph")),
        "humidity": _num(cur.get("humidity")),
        "uv": _num(cur.get("uv")),
        "vis_km": _num(cur.get("vis_km")),
        "condition_text": (cur.get("condition") or {}).get("text"),
        "condition_icon": _icon_url((cur.get("condition") or {}).get("icon")),
    }


# ── Public helpers used by routes and the planner ──────────────────────────


def search_locations(query: str) -> list[dict[str, Any]]:
    """GET /v1/search.json"""
    return [
        {
            "weatherapi_id": r.get("id"),
            "name": r.get("name"),
            "region": r.get("region"),
            "country": r.get("country"),
            "lat": r.get("lat"),
            "lon": r.get("lon"),
        }
        for r in get_client().search(query)
    ]


def fetch_forecast(query: str, days: int | None = None) -> dict[str, Any]:
    """GET /v1/forecast.json, normalized."""
    return get_client().forecast(query, days or get_settings().weather_forecast_days)


def fetch_current(query: str) -> dict[str, Any]:
    """GET /v1/current.json, normalized."""
    return get_client().current(query)


def store_snapshot(db: Session, location: Location, values: dict[str, Any]) -> ForecastSnapshot:
    snapshot = ForecastSnapshot(
        provider=PROVIDER,
        location_id=location.id,
        forecast_days=len(values["days"]),
        values=values,
    )
    db.add(snapshot)
    db.flush()
    return snapshot


def latest_snapshot(db: Session, location: Location) -> ForecastSnapshot | None:
    return db.scalar(
        select(ForecastSnapshot)
        .where(ForecastSnapshot.location_id == location.id, ForecastSnapshot.provider == PROVIDER)
        .order_by(ForecastSnapshot.retrieved_at.desc(), ForecastSnapshot.id.desc())
        .limit(1)
    )


def snapshot_age_seconds(snapshot: ForecastSnapshot) -> float:
    return (datetime.now(timezone.utc) - as_utc(snapshot.retrieved_at)).total_seconds()


def get_forecast(db: Session, location: Location, force_refresh: bool = False) -> ForecastSnapshot:
    """Latest snapshot if younger than WEATHER_CACHE_TTL_SECONDS; otherwise fetch a new one.

    If the provider fails and an older snapshot exists, that snapshot is returned with
    `values["stale"] = True` (not persisted) so callers can tell the user.
    """
    settings = get_settings()
    latest = latest_snapshot(db, location)
    ttl = timedelta(seconds=settings.weather_cache_ttl_seconds)
    if latest and not force_refresh and datetime.now(timezone.utc) - as_utc(latest.retrieved_at) < ttl:
        return latest

    log.info("Fetching forecast for location %s", location.id)
    try:
        values = fetch_forecast(location.provider_ref, settings.weather_forecast_days)
    except WeatherError as exc:
        if latest is None:
            raise
        log.warning("Forecast fetch failed (%s); using snapshot %s", exc, latest.id)
        db.expunge(latest)  # flag in memory only
        latest.values = {**latest.values, "stale": True, "stale_reason": str(exc)}
        return latest
    snapshot = store_snapshot(db, location, values)
    db.commit()
    return snapshot
