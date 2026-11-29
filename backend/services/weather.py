"""Forecast providers (Open-Meteo, WeatherAPI.com) and the cache backed by `forecast_snapshots`.

Providers:
* Open-Meteo Forecast API (default, FORECAST_PROVIDER=open-meteo): 7-day hourly forecast, free,
  no key. Data by Open-Meteo.com (CC BY 4.0).
* WeatherAPI.com: location search, current conditions, and the forecast fallback when Open-Meteo
  is unreachable (the free plan returns 3 days; later days become tentative in the planner).

Design:
* `_RetryingClient` owns HTTP concerns: timeouts, retries with exponential backoff and jitter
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
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import ForecastSnapshot, Location, as_utc

log = logging.getLogger(__name__)
PROVIDER = "weatherapi"
OPEN_METEO = "open-meteo"
NORMALIZATION_VERSION = 2
FALLBACK_RETRY_SECONDS = 900  # a fallback (shorter) forecast is re-tried sooner than the normal TTL

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class WeatherError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class _RetryingClient:
    """Shared HTTP behaviour for every forecast provider (retries, backoff, throttle, redaction)."""

    _key = ""

    def __init__(
        self,
        timeout: float = 10.0,
        max_retries: int = 3,
        backoff_base: float = 0.5,
        backoff_max: float = 8.0,
        min_interval: float = 0.2,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = _time.sleep,
    ):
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

    def _get(self, url: str, params: dict[str, Any], name: str = "Weather provider") -> httpx.Response:
        """GET with retries on timeouts, 429 and 5xx. Returns the first non-retryable response."""
        last_problem = "unknown error"
        for attempt in range(self._max_retries + 1):
            self._throttle()
            try:
                resp = self._http.get(url, params=params)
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
                return resp
            if attempt < self._max_retries:
                self._sleep(self._delay(attempt, None))
        raise WeatherError(f"{name} {last_problem} after {self._max_retries + 1} attempts", 502)


class WeatherAPIClient(_RetryingClient):
    def __init__(self, api_key: str, base_url: str = "https://api.weatherapi.com/v1", **kwargs: Any):
        super().__init__(**kwargs)
        self._key = api_key
        self._base = base_url.rstrip("/")

    def get(self, path: str, params: dict[str, Any]) -> Any:
        if not self._key:
            raise WeatherError("WEATHERAPI_KEY is not set. Add it to backend/.env.", 503)
        return self._parse(self._get(f"{self._base}/{path}", {"key": self._key, **params}))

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

    def location(self, query: str) -> dict[str, Any]:
        """Name, region, country, coordinates and IANA timezone (from current.json)."""
        data = self.get("current.json", {"q": query, "aqi": "no"})
        try:
            loc = data["location"]
            return {"name": loc["name"], "region": loc.get("region"), "country": loc.get("country"),
                    "lat": float(loc["lat"]), "lon": float(loc["lon"]), "tz_id": loc["tz_id"]}
        except (KeyError, TypeError, ValueError):
            raise WeatherError("Weather provider returned an unexpected location response") from None


class OpenMeteoClient(_RetryingClient):
    """Open-Meteo Forecast API (https://open-meteo.com/en/docs). No API key."""

    def __init__(self, base_url: str = "https://api.open-meteo.com/v1/forecast", **kwargs: Any):
        super().__init__(**kwargs)
        self._url = base_url

    def forecast(self, location: dict[str, Any], days: int) -> dict[str, Any]:
        params = {
            "latitude": round(float(location["lat"]), 4),
            "longitude": round(float(location["lon"]), 4),
            "hourly": ",".join(OM_HOURLY),
            "daily": "sunrise,sunset",
            "timezone": location["tz_id"],
            # One extra day: the preceding-hour sums stamped 00:00 the next day belong to 23:00.
            "forecast_days": min(days + 1, 16),
            "wind_speed_unit": "kmh",
            "temperature_unit": "celsius",
            "precipitation_unit": "mm",
            "timeformat": "unixtime",
        }
        resp = self._get(self._url, params, "Open-Meteo")
        try:
            data = resp.json()
        except ValueError:
            raise WeatherError(f"Open-Meteo returned non-JSON ({resp.status_code})") from None
        if resp.status_code != 200 or not isinstance(data, dict) or data.get("error"):
            reason = data.get("reason") if isinstance(data, dict) else None
            raise WeatherError(f"Open-Meteo error: {reason or resp.status_code}", 502)
        return normalize_open_meteo(data, location, days)


_client: WeatherAPIClient | None = None
_om_client: OpenMeteoClient | None = None


def get_open_meteo() -> OpenMeteoClient:
    global _om_client
    if _om_client is None:
        s = get_settings()
        _om_client = OpenMeteoClient(s.open_meteo_forecast_url, timeout=s.weather_timeout_seconds,
                                     max_retries=s.weather_max_retries)
    return _om_client


def set_open_meteo(client: OpenMeteoClient | None) -> None:
    global _om_client
    _om_client = client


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


# ── Open-Meteo normalization ───────────────────────────────────────────────

OM_HOURLY = (
    "temperature_2m", "apparent_temperature", "precipitation_probability", "precipitation", "snowfall",
    "weather_code", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "relative_humidity_2m",
    "uv_index", "visibility", "is_day",
)
# Open-Meteo stamps these with the END of the hour they describe ("of the preceding hour"):
# precipitation and snowfall are sums, precipitation_probability is for > 0.1 mm in that hour,
# gusts are the hourly maximum and UV the hourly mean. Our hours are labelled by their START
# (as WeatherAPI's are), so hour [t, t+1h) takes these values from the stamp t + 1h.
OM_PRECEDING_HOUR = {"precipitation", "snowfall", "precipitation_probability", "wind_gusts_10m", "uv_index"}
OM_UNITS = {"temperature_2m": "°C", "apparent_temperature": "°C", "precipitation": "mm", "snowfall": "cm",
            "wind_speed_10m": "km/h", "wind_gusts_10m": "km/h", "visibility": "m"}
# WMO weather interpretation codes (Open-Meteo docs) → text and the closest WeatherAPI icon.
WMO = {
    0: ("Clear", 113), 1: ("Mainly clear", 116), 2: ("Partly cloudy", 116), 3: ("Overcast", 122),
    45: ("Fog", 248), 48: ("Freezing fog", 260),
    51: ("Light drizzle", 266), 53: ("Drizzle", 266), 55: ("Heavy drizzle", 266),
    56: ("Light freezing drizzle", 281), 57: ("Freezing drizzle", 284),
    61: ("Light rain", 296), 63: ("Moderate rain", 302), 65: ("Heavy rain", 308),
    66: ("Light freezing rain", 311), 67: ("Freezing rain", 314),
    71: ("Light snow", 326), 73: ("Moderate snow", 332), 75: ("Heavy snow", 338), 77: ("Snow grains", 350),
    80: ("Light rain showers", 353), 81: ("Rain showers", 356), 82: ("Violent rain showers", 359),
    85: ("Light snow showers", 368), 86: ("Heavy snow showers", 371),
    95: ("Thunderstorm", 389), 96: ("Thunderstorm with hail", 395), 97: ("Heavy thunderstorm", 389),
    99: ("Thunderstorm with heavy hail", 395),
}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def _compass(degrees: float | None) -> str | None:
    return None if degrees is None else COMPASS[int((degrees % 360) / 22.5 + 0.5) % 16]


def _clock(epoch: Any, tz: ZoneInfo) -> str:
    """Sunrise/sunset in WeatherAPI's "06:45 AM" format (empty when unknown, e.g. polar)."""
    try:
        return datetime.fromtimestamp(int(epoch), tz).strftime("%I:%M %p")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def normalize_open_meteo(raw: dict[str, Any], location: dict[str, Any], days: int) -> dict[str, Any]:
    """Open-Meteo response → the same schema as `normalize_forecast` (first `days` local days).

    Hours whose temperature, feels-like, wind or precipitation probability is missing are left
    out (never filled in); `missing_hours` counts them and the planner treats a window that
    touches a gap as not covered. Snow chance is the precipitation probability when that hour's
    precipitation is forecast as snow (WMO snow code or snow water-equivalent ≥ half the total),
    otherwise 0: Open-Meteo has no separate snow probability.
    """
    try:
        hourly, daily = raw["hourly"], raw["daily"]
        times = [int(t) for t in hourly["time"]]
        tz = ZoneInfo(raw.get("timezone") or location["tz_id"])
    except (KeyError, TypeError, ValueError):
        raise WeatherError("Open-Meteo returned an unexpected forecast response") from None
    units = raw.get("hourly_units") or {}
    for var, unit in OM_UNITS.items():
        if var in units and units[var] != unit:
            raise WeatherError(f"Open-Meteo returned {var} in {units[var]}, expected {unit}")
    index = {t: i for i, t in enumerate(times)}

    def at(var: str, epoch: int) -> float | None:
        i = index.get(epoch)
        series = hourly.get(var)
        if i is None or series is None or i >= len(series):
            return None
        return _num(series[i])

    day_dates = [datetime.fromtimestamp(int(t), tz).date().isoformat() for t in daily.get("time", [])][:days]
    by_day: dict[str, dict[str, Any]] = {}
    for k, d in enumerate(day_dates):
        by_day[d] = {"date": d, "sunrise": _clock((daily.get("sunrise") or [None] * (k + 1))[k], tz),
                     "sunset": _clock((daily.get("sunset") or [None] * (k + 1))[k], tz), "hours": []}
    missing = 0
    for t in times:
        local = datetime.fromtimestamp(t, tz)
        day = by_day.get(local.date().isoformat())
        if day is None:
            continue

        def get(var: str) -> float | None:
            return at(var, t + 3600 if var in OM_PRECEDING_HOUR else t)

        temp, feels, wind, prob = (get("temperature_2m"), get("apparent_temperature"),
                                   get("wind_speed_10m"), get("precipitation_probability"))
        if temp is None or feels is None or wind is None or prob is None:
            missing += 1
            continue
        precip, snow_cm = get("precipitation"), get("snowfall")
        code_raw = get("weather_code")
        code = int(code_raw) if code_raw is not None else None
        snow_we_mm = snow_cm * 10 / 7 if snow_cm is not None else 0.0  # docs: 7 cm of snow ≈ 10 mm of water
        is_snow = code in SNOW_CODES or (precip is not None and precip > 0 and snow_we_mm >= precip / 2)
        text, icon_code = WMO.get(code, ("Unknown", None)) if code is not None else ("Unknown", None)
        is_day = get("is_day")
        vis = get("visibility")
        day["hours"].append({
            "time_epoch": t,
            "time": local.strftime("%Y-%m-%d %H:%M"),
            "temp_c": temp,
            "feelslike_c": feels,
            "chance_of_rain": int(round(prob)),
            "chance_of_snow": int(round(prob)) if is_snow else 0,
            "precip_mm": precip,
            "wind_kph": wind,
            "wind_degree": get("wind_direction_10m"),
            "wind_dir": _compass(get("wind_direction_10m")),
            "gust_kph": get("wind_gusts_10m"),
            "humidity": get("relative_humidity_2m"),
            "uv": get("uv_index"),
            "vis_km": round(vis / 1000, 1) if vis is not None else None,
            "condition_text": text,
            "condition_icon": (f"https://cdn.weatherapi.com/weather/64x64/{'night' if is_day == 0 else 'day'}/{icon_code}.png"
                               if icon_code else None),
        })
    return {
        "normalization_version": NORMALIZATION_VERSION,
        "provider": OPEN_METEO,
        "model": "best_match",
        "issued_at": None,  # Open-Meteo blends several models and doesn't report one run time
        "attribution": "Weather data by Open-Meteo.com (CC BY 4.0)",
        "missing_hours": missing,
        "location": {k: location.get(k) for k in ("name", "region", "country", "lat", "lon", "tz_id")},
        "days": [by_day[d] for d in day_dates],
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
    """WeatherAPI GET /v1/forecast.json, normalized (the fallback provider)."""
    return get_client().forecast(query, days or get_settings().weatherapi_forecast_days)


def fetch_location(query: str) -> dict[str, Any]:
    """WeatherAPI location lookup: name, coordinates and timezone."""
    return get_client().location(query)


def _location_info(location: Location) -> dict[str, Any]:
    return {"name": location.name, "region": location.region, "country": location.country,
            "lat": location.lat, "lon": location.lon, "tz_id": location.timezone}


def fetch_location_forecast(location: Location) -> dict[str, Any]:
    """Primary provider, falling back to WeatherAPI when Open-Meteo fails.

    The fallback forecast is shorter (3 days on the free plan); it carries `fallback_reason`,
    and the planner marks later days tentative instead of inventing weather for them.
    """
    s = get_settings()
    if s.forecast_provider != OPEN_METEO:
        return fetch_forecast(location.provider_ref)
    try:
        values = get_open_meteo().forecast(_location_info(location), s.weather_forecast_days)
        if not any(d["hours"] for d in values["days"]):
            raise WeatherError("Open-Meteo returned no usable hours")
        return values
    except WeatherError as exc:
        log.warning("Open-Meteo forecast failed (%s); falling back to WeatherAPI", exc)
        values = fetch_forecast(location.provider_ref)
        values["fallback_reason"] = (f"Open-Meteo was unavailable ({exc}), so this uses WeatherAPI's "
                                     f"{len(values['days'])}-day forecast")
        return values


def fetch_current(query: str) -> dict[str, Any]:
    """GET /v1/current.json, normalized."""
    return get_client().current(query)


def store_snapshot(db: Session, location: Location, values: dict[str, Any]) -> ForecastSnapshot:
    snapshot = ForecastSnapshot(
        provider=values.get("provider", PROVIDER),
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
        .where(ForecastSnapshot.location_id == location.id, ForecastSnapshot.provider.in_((PROVIDER, OPEN_METEO)))
        .order_by(ForecastSnapshot.retrieved_at.desc(), ForecastSnapshot.id.desc())
        .limit(1)
    )


def snapshot_age_seconds(snapshot: ForecastSnapshot) -> float:
    return (datetime.now(timezone.utc) - as_utc(snapshot.retrieved_at)).total_seconds()


def _wanted_provider() -> str:
    return OPEN_METEO if get_settings().forecast_provider == OPEN_METEO else PROVIDER


def get_forecast(db: Session, location: Location, force_refresh: bool = False) -> ForecastSnapshot:
    """Latest snapshot if younger than WEATHER_CACHE_TTL_SECONDS; otherwise fetch a new one.

    If the provider fails and an older snapshot exists, that snapshot is returned with
    `values["stale"] = True` (not persisted) so callers can tell the user.
    """
    settings = get_settings()
    latest = latest_snapshot(db, location)
    ttl = timedelta(seconds=settings.weather_cache_ttl_seconds)
    if latest is not None and (latest.values.get("fallback_reason") or latest.provider != _wanted_provider()):
        ttl = min(ttl, timedelta(seconds=FALLBACK_RETRY_SECONDS))  # try the primary provider again soon
    if latest and not force_refresh and datetime.now(timezone.utc) - as_utc(latest.retrieved_at) < ttl:
        return latest

    log.info("Fetching forecast for location %s", location.id)
    try:
        values = fetch_location_forecast(location)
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
