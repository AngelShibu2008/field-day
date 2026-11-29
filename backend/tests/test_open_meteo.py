"""Open-Meteo 7-day forecast provider: normalization, gaps, fallback, 7-day planning coverage.

All weather here is SYNTHETIC (FixtureOpenMeteo / FakeEnsemble); no network is used.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from backend.config import get_settings
from backend.services import candidates as cand
from backend.schemas import PreferredConditions, WeatherLimits
from backend.services.weather import WeatherError, normalize_open_meteo

from .fake_ensemble import FakeEnsemble
from .fixtures import TZ, make_open_meteo
from .test_api import setup_user

LOC = {"name": "Fixtureville", "region": "Test", "country": "Nowhere", "lat": 47.6, "lon": -122.3, "tz_id": TZ}
DAY = date(2026, 6, 10)  # no DST change in the 8 days that follow


def stamp(d: date, hour: int) -> datetime:
    return datetime(d.year, d.month, d.day, hour, tzinfo=ZoneInfo(TZ))


def test_seven_full_days_in_local_time():
    fc = normalize_open_meteo(make_open_meteo(DAY, 8), LOC, 7)
    assert [d["date"] for d in fc["days"]] == [(DAY + timedelta(days=i)).isoformat() for i in range(7)]
    assert all(len(d["hours"]) == 24 for d in fc["days"])
    first = fc["days"][0]["hours"][0]
    assert first["time"] == f"{DAY.isoformat()} 00:00" and first["time_epoch"] == int(stamp(DAY, 0).timestamp())
    assert fc["days"][0]["sunrise"] == "07:00 AM" and fc["days"][0]["sunset"] == "05:00 PM"
    assert fc["provider"] == "open-meteo" and "Open-Meteo" in fc["attribution"] and fc["missing_hours"] == 0
    # 23:00 on day 7 takes its preceding-hour values from 00:00 of day 8 (why one extra day is requested)
    assert fc["days"][6]["hours"][-1]["time"].endswith("23:00") and fc["days"][6]["hours"][-1]["precip_mm"] == 0.0


def test_preceding_hour_values_move_to_the_hour_they_describe():
    wet_end = stamp(DAY, 15)  # Open-Meteo stamps 15:00 with the 14:00–15:00 sum

    def shower(dt, v):
        if dt == wet_end:
            v.update(precipitation=3.2, precipitation_probability=80, wind_gusts_10m=55.0, uv_index=4.0)
        if dt == stamp(DAY, 14):
            v.update(weather_code=63, temperature_2m=11.5)  # instantaneous: stays at 14:00

    hours = {h["time"][11:16]: h for h in normalize_open_meteo(make_open_meteo(DAY, 2, override=shower), LOC, 1)["days"][0]["hours"]}
    h14, h15 = hours["14:00"], hours["15:00"]
    assert (h14["precip_mm"], h14["chance_of_rain"], h14["gust_kph"], h14["uv"]) == (3.2, 80, 55.0, 4.0)
    assert h15["precip_mm"] == 0.0 and h15["chance_of_rain"] == 10
    assert h14["temp_c"] == 11.5 and h14["condition_text"] == "Moderate rain" and h14["condition_icon"].endswith("/day/302.png")


def test_units_and_derived_fields():
    def snowy(dt, v):
        if dt == stamp(DAY, 9):
            v.update(snowfall=1.4, precipitation=2.0, precipitation_probability=70, weather_code=71)

    fc = normalize_open_meteo(make_open_meteo(DAY, 2, override=snowy), LOC, 1)
    h8 = fc["days"][0]["hours"][8]  # 08:00–09:00 (snowfall stamped 09:00)
    assert h8["chance_of_snow"] == 70 and h8["chance_of_rain"] == 70
    other = fc["days"][0]["hours"][12]
    assert other["chance_of_snow"] == 0 and other["vis_km"] == 24.1 and other["wind_dir"] == "SSW"
    night = fc["days"][0]["hours"][2]
    assert "/night/" in night["condition_icon"]


def test_wrong_units_are_rejected_not_converted_silently():
    raw = make_open_meteo(DAY, 2)
    raw["hourly_units"]["temperature_2m"] = "°F"
    with pytest.raises(WeatherError, match="°F"):
        normalize_open_meteo(raw, LOC, 1)


def test_missing_values_leave_a_gap_and_windows_over_it_are_not_candidates():
    gap = stamp(DAY, 12)

    def hole(dt, v):
        if dt == gap:
            v["temperature_2m"] = None

    fc = normalize_open_meteo(make_open_meteo(DAY, 2, override=hole), LOC, 1)
    assert fc["missing_hours"] == 1
    assert not any(h["time"].endswith("12:00") for h in fc["days"][0]["hours"])  # dropped, not filled in
    day = fc["days"][0]
    tz = ZoneInfo(TZ)
    over_gap = cand.evaluate_window(day, int(stamp(DAY, 11).timestamp()) + 1800, int(stamp(DAY, 12).timestamp()) + 1800,
                                    tz, DAY, WeatherLimits(), PreferredConditions())
    assert over_gap is None
    clear = cand.evaluate_window(day, int(stamp(DAY, 10).timestamp()), int(stamp(DAY, 11).timestamp()),
                                 tz, DAY, WeatherLimits(), PreferredConditions())
    assert clear is not None


def test_dst_fall_back_day_has_25_hours():
    fall = date(2026, 11, 1)  # US DST ends
    fc = normalize_open_meteo(make_open_meteo(fall, 2), LOC, 1)
    assert len(fc["days"][0]["hours"]) == 25


def test_request_parameters(open_meteo, api, user_headers):
    setup_user(api, user_headers)
    req = open_meteo.calls[-1]
    p = req.url.params
    assert p["forecast_days"] == "8" and p["timezone"] == TZ and p["timeformat"] == "unixtime"
    assert p["wind_speed_unit"] == "kmh" and "precipitation_probability" in p["hourly"]
    assert "key" not in p  # Open-Meteo needs no key; the WeatherAPI key must never be sent there


def test_retries_then_succeeds(open_meteo, api, user_headers):
    open_meteo.queue = [httpx.Response(503, json={"error": True, "reason": "busy"})]
    loc, _ = setup_user(api, user_headers)
    fc = api.get(f"/api/locations/{loc['id']}/forecast", headers=user_headers).json()
    assert fc["provider"] == "open-meteo" and len(fc["days"]) == 7 and open_meteo.sleeps


def test_seven_day_plan_has_real_weather_every_day(open_meteo, api, user_headers):
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 7}, start="07:00", end="16:00")
    fc = api.get(f"/api/weather/{loc['id']}", headers=h).json()["forecast"]
    assert fc["provider"] == "open-meteo" and len(fc["days"]) == 7 and fc["fallback_reason"] is None
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    full = api.get(f"/api/plans/{plan['id']}", params={"include_candidates": True}, headers=h).json()
    cand_days = {c["start"][:10] for c in full["candidates"]}
    today = datetime.now(ZoneInfo(TZ)).date()
    expected = {(today + timedelta(days=i)).isoformat() for i in range(1, 7)}  # today may be past 16:00
    assert expected <= cand_days
    assert not any(c["provisional"] for c in full["candidates"])
    assert len(plan["sessions"]) >= 6 and "tentative" not in (plan["notes"] or "")
    assert all(s.get("weather", {}).get("condition_text") != "Forecast not out yet" for s in plan["sessions"])


def test_rain_on_day_six_is_avoided(open_meteo, api, user_headers):
    h = user_headers
    today = datetime.now(ZoneInfo(TZ)).date()
    wet_day = today + timedelta(days=5)

    def rain(dt, v):
        if dt.date() == wet_day or (dt.date() == wet_day + timedelta(days=1) and dt.hour == 0):
            v.update(precipitation=4.0, precipitation_probability=95, weather_code=65)

    open_meteo.override = rain
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 7}, start="07:00", end="16:00")
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    assert wet_day.isoformat() not in {s["start"][:10] for s in plan["sessions"]}
    full = api.get(f"/api/plans/{plan['id']}", params={"include_candidates": True}, headers=h).json()
    wet = [c for c in full["candidates"] if c["start"][:10] == wet_day.isoformat()]
    assert wet and not any(c["eligible"] for c in wet) and not any(c["provisional"] for c in wet)


def test_falls_back_to_weatherapi_and_marks_later_days_tentative(open_meteo, api, user_headers):
    open_meteo.fail = True
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 7}, start="07:00", end="16:00")
    fc = api.get(f"/api/weather/{loc['id']}", headers=h).json()["forecast"]
    assert fc["provider"] == "weatherapi" and len(fc["days"]) == 3 and "Open-Meteo was unavailable" in fc["fallback_reason"]
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    assert "tentative" in plan["notes"]  # days 4–7 are not given invented weather


def test_fallback_snapshot_is_retried_sooner(open_meteo, api, user_headers, monkeypatch):
    from backend.services import weather

    open_meteo.fail = True
    loc, _ = setup_user(api, user_headers)
    assert api.get(f"/api/locations/{loc['id']}/forecast", headers=user_headers).json()["provider"] == "weatherapi"
    open_meteo.fail = False
    monkeypatch.setattr(weather, "FALLBACK_RETRY_SECONDS", 0)
    assert api.get(f"/api/locations/{loc['id']}/forecast", headers=user_headers).json()["provider"] == "open-meteo"


def test_ensemble_is_requested_for_the_whole_horizon(open_meteo, api, user_headers):
    ens = FakeEnsemble(members=4, days=8).install()
    seen = {}
    original = ens.handler

    def spy(request):
        if not request.url.path.endswith("/meta.json"):
            seen["days"] = int(request.url.params["forecast_days"])
        return original(request)

    from backend.services import ensemble

    ensemble.set_transport(httpx.MockTransport(spy))
    h = user_headers
    loc, goal = setup_user(api, h, {"duration_minutes": 30, "sessions_per_week": 5}, start="07:00", end="16:00")
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    assert seen["days"] >= get_settings().planning_horizon_days
    risk = api.get(f"/api/plans/{plan['id']}/risk", headers=h).json()
    assert risk["available"]
    last_day = max(s["start"][:10] for s in plan["sessions"])
    assert last_day >= (datetime.now(ZoneInfo(TZ)).date() + timedelta(days=4)).isoformat()
