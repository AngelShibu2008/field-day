"""SYNTHETIC TEST FIXTURES — not real weather.

Builds WeatherAPI-shaped JSON from simple deterministic rules so tests can assert exact
behaviour. Never used outside the test suite.
"""

from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from backend.services.weather import WeatherAPIClient

TZ = "America/Los_Angeles"


def hour_values(dt: datetime) -> dict[str, Any]:
    """Default fixture weather: mild, dry, light wind, warmer mid-afternoon."""
    temp = 10 + 6 * max(0.0, 1 - abs(dt.hour - 15) / 8)
    return {
        "temp_c": round(temp, 1),
        "feelslike_c": round(temp - 1, 1),
        "chance_of_rain": 10,
        "chance_of_snow": 0,
        "precip_mm": 0.0,
        "wind_kph": 8.0,
        "wind_degree": 200,
        "wind_dir": "SSW",
        "gust_kph": 14.0,
        "humidity": 70,
        "uv": 2.0,
        "vis_km": 10.0,
        "condition": {"text": "FIXTURE partly cloudy", "icon": "//cdn.example/fixture.png"},
    }


def make_forecast(
    start: date,
    days: int = 3,
    tz: str = TZ,
    override: Callable[[datetime, dict[str, Any]], None] | None = None,
    sunrise: str = "07:00 AM",
    sunset: str = "05:00 PM",
    drop_keys: tuple[str, ...] = (),
) -> dict[str, Any]:
    zone = ZoneInfo(tz)
    forecastday = []
    for i in range(days):
        day = start + timedelta(days=i)
        hours = []
        stamp = datetime.combine(day, time(0), tzinfo=zone)
        end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone)
        while stamp < end:  # real hour steps, so DST days have 23 or 25 entries
            values = hour_values(stamp)
            if override:
                override(stamp, values)
            for k in drop_keys:
                values.pop(k, None)
            hours.append({"time_epoch": int(stamp.timestamp()), "time": stamp.strftime("%Y-%m-%d %H:%M"), **values})
            stamp = datetime.fromtimestamp(stamp.timestamp() + 3600, zone)
        forecastday.append({"date": day.isoformat(), "astro": {"sunrise": sunrise, "sunset": sunset}, "hour": hours})
    now = int(datetime.now(zone).timestamp())
    return {
        "location": {"name": "Fixtureville", "region": "Test", "country": "Nowhere", "lat": 47.6, "lon": -122.3, "tz_id": tz},
        "current": {"last_updated_epoch": now, "temp_c": 12.0, "feelslike_c": 11.0, "wind_kph": 8.0,
                    "condition": {"text": "FIXTURE clear", "icon": "//cdn.example/now.png"}},
        "forecast": {"forecastday": forecastday},
    }


class FixtureWeather:
    """Fake WeatherAPI server. Tests mutate `forecast`, `responses` or `fail` as needed."""

    def __init__(self, tz: str = TZ):
        self.tz = tz
        self.forecast = make_forecast(datetime.now(ZoneInfo(tz)).date(), 3, tz)
        self.queue: list[httpx.Response] = []  # responses served before normal behaviour
        self.fail = False
        self.calls: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.queue:
            return self.queue.pop(0)
        if self.fail:
            return httpx.Response(503, json={"error": {"code": 9999, "message": "FIXTURE outage"}})
        path = request.url.path
        if path.endswith("/search.json"):
            return httpx.Response(200, json=[{"id": 4242, "name": "Fixtureville", "region": "Test",
                                              "country": "Nowhere", "lat": 47.6, "lon": -122.3}])
        if path.endswith("/forecast.json"):
            return httpx.Response(200, json=self.forecast)
        if path.endswith("/current.json"):
            return httpx.Response(200, json={"location": self.forecast["location"], "current": self.forecast["current"]})
        return httpx.Response(404, json={"error": {"message": "unknown fixture path"}})

    def client(self, key: str, **kwargs: Any) -> WeatherAPIClient:
        kwargs.setdefault("min_interval", 0.0)
        return WeatherAPIClient(key, transport=httpx.MockTransport(self.handler), sleep=self.sleeps.append, **kwargs)
