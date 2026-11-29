"""SYNTHETIC ensemble fixture (Open-Meteo response shape). Not real weather."""

from collections.abc import Callable
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx

from backend.services import ensemble

from .fixtures import TZ


class FakeEnsemble:
    def __init__(self, members: int = 10, wet: Callable[[datetime, int], bool] | None = None, days: int = 8):
        self.members, self.wet, self.days = members, wet or (lambda dt, m: False), days
        self.calls = 0

    def payload(self) -> dict:
        zone = ZoneInfo(TZ)
        start = datetime.combine(datetime.now(zone).date() - timedelta(days=1), time(0), zone)
        times = [int(start.timestamp()) + 3600 * h for h in range(24 * (self.days + 1))]
        hourly: dict = {"time": times}
        for m in range(self.members):
            suffix = "" if m == 0 else f"_member{m:02d}"
            rows = {"temperature_2m": [], "apparent_temperature": [], "precipitation": [], "wind_speed_10m": [], "wind_gusts_10m": []}
            for t in times:
                dt = datetime.fromtimestamp(t, zone)
                temp = 10 + 6 * max(0.0, 1 - abs(dt.hour - 15) / 8)
                rows["temperature_2m"].append(round(temp, 1))
                rows["apparent_temperature"].append(round(temp - 1, 1))
                rows["precipitation"].append(2.0 if self.wet(dt, m) else 0.0)
                rows["wind_speed_10m"].append(8.0)
                rows["wind_gusts_10m"].append(14.0)
            for k, v in rows.items():
                hourly[k + suffix] = v
        units = {k: ("mm" if k.startswith("precipitation") else "km/h" if k.startswith("wind") else "°C") for k in hourly if k != "time"}
        return {"latitude": 47.6, "longitude": -122.3, "elevation": 50.0, "hourly": hourly, "hourly_units": units}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/meta.json"):
            return httpx.Response(200, json={"last_run_initialisation_time": 1795521600, "temporal_resolution_seconds": 10800})
        self.calls += 1
        assert request.url.params["timeformat"] == "unixtime"
        return httpx.Response(200, json=self.payload())

    def install(self) -> "FakeEnsemble":
        ensemble.set_transport(httpx.MockTransport(self.handler))
        return self
