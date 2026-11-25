from datetime import date

import httpx
import pytest

from backend.services.weather import WeatherAPIClient, WeatherError, normalize_forecast

from .conftest import FAKE_KEY
from .fixtures import FixtureWeather, make_forecast


def test_normalizes_extended_fields_and_issue_time():
    raw = make_forecast(date(2026, 6, 1), 1)
    out = normalize_forecast(raw)
    hour = out["days"][0]["hours"][12]
    assert out["issued_at"] == raw["current"]["last_updated_epoch"]
    assert out["location"]["tz_id"] == "America/Los_Angeles"
    for key in ("precip_mm", "gust_kph", "wind_degree", "wind_dir", "humidity", "uv", "vis_km"):
        assert hour[key] is not None, key
    assert hour["condition_icon"].startswith("https://")
    assert len(out["days"][0]["hours"]) == 24


def test_missing_optional_fields_become_none():
    raw = make_forecast(date(2026, 6, 1), 1, drop_keys=("gust_kph", "uv", "precip_mm", "humidity"))
    hour = normalize_forecast(raw)["days"][0]["hours"][0]
    assert hour["gust_kph"] is None and hour["uv"] is None and hour["precip_mm"] is None


def test_missing_required_field_is_a_provider_error():
    raw = make_forecast(date(2026, 6, 1), 1, drop_keys=("temp_c",))
    with pytest.raises(WeatherError, match="temp_c"):
        normalize_forecast(raw)


def test_retries_5xx_with_backoff_then_succeeds():
    server = FixtureWeather()
    server.queue = [httpx.Response(503, json={}), httpx.Response(502, json={})]
    client = server.client(FAKE_KEY, max_retries=3)
    assert client.forecast("Fixtureville", 3)["days"]
    assert len(server.calls) == 3
    assert len(server.sleeps) == 2 and server.sleeps[1] > 0


def test_rate_limit_honours_retry_after():
    server = FixtureWeather()
    server.queue = [httpx.Response(429, headers={"Retry-After": "2"}, json={})]
    server.client(FAKE_KEY).search("x")
    assert server.sleeps == [2.0]


def test_gives_up_after_max_retries():
    server = FixtureWeather()
    server.fail = True
    with pytest.raises(WeatherError, match="after 3 attempts"):
        server.client(FAKE_KEY, max_retries=2).forecast("x", 3)
    assert len(server.calls) == 3


def test_client_errors_are_not_retried_and_never_leak_the_key():
    server = FixtureWeather()
    server.queue = [httpx.Response(401, json={"error": {"message": f"API key {FAKE_KEY} is invalid"}})]
    with pytest.raises(WeatherError) as info:
        server.client(FAKE_KEY).forecast("x", 3)
    assert len(server.calls) == 1
    assert FAKE_KEY not in str(info.value)


def test_timeouts_retry_and_report_without_url():
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ConnectTimeout("timed out", request=request)

    client = WeatherAPIClient(FAKE_KEY, transport=httpx.MockTransport(handler), sleep=lambda s: None, max_retries=1, min_interval=0)
    with pytest.raises(WeatherError) as info:
        client.forecast("x", 3)
    assert len(calls) == 2
    assert "timed out" in str(info.value) and FAKE_KEY not in str(info.value)


def test_missing_key_fails_fast():
    with pytest.raises(WeatherError) as info:
        WeatherAPIClient("").forecast("x", 3)
    assert info.value.status_code == 503
