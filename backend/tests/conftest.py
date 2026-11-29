"""Test configuration. Must run before `backend` is imported: settings are read once.

Every test uses a throwaway SQLite database and a fake WeatherAPI key. No test talks to a real
provider; weather comes from the synthetic FIXTURE forecasts in `fixtures.py`.
"""

import os
import tempfile
import uuid

import pytest

_TMP = tempfile.mkdtemp(prefix="sunpocket-tests-")
FAKE_KEY = "test-key-DO-NOT-LEAK-7f3a9c"
# TEST_DATABASE_URL runs the suite against another database (e.g. PostgreSQL, as on Railway).
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_TMP}/test.db"
os.environ["WEATHERAPI_KEY"] = FAKE_KEY
os.environ["WEATHER_CACHE_TTL_SECONDS"] = "3600"
os.environ["PLANNING_HORIZON_DAYS"] = "7"
# Existing tests use the WeatherAPI fixture; Open-Meteo tests switch FORECAST_PROVIDER themselves.
os.environ["FORECAST_PROVIDER"] = "weatherapi"
os.environ["WEATHER_FORECAST_DAYS"] = "7"
os.environ["WEATHERAPI_FORECAST_DAYS"] = "3"
os.environ["CANDIDATE_STEP_MINUTES"] = "15"
# Real values in backend/.env must never reach tests: env vars take precedence over the file.
os.environ["GEMINI_API_KEY"] = ""
os.environ["GOOGLE_CLIENT_ID"] = "test-client.apps.googleusercontent.com"
os.environ["GOOGLE_CLIENT_SECRET"] = "test-secret-DO-NOT-LEAK"
os.environ["GOOGLE_REDIRECT_URI"] = "http://localhost:8000/auth/google/callback"
os.environ["FRONTEND_URL"] = "http://localhost:8443"
os.environ["NWS_USER_AGENT"] = "sunpocket-tests (tests@example.com)"
from cryptography.fernet import Fernet  # noqa: E402

os.environ["TOKEN_ENCRYPTION_KEY"] = Fernet.generate_key().decode()

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import app  # noqa: E402
from backend.services import google_calendar, weather  # noqa: E402
from backend.services.assistant import llm  # noqa: E402

from .fixtures import FixtureWeather  # noqa: E402


@pytest.fixture
def fixture_weather():
    """A FixtureWeather server installed as the process-wide WeatherAPI client."""
    server = FixtureWeather()
    weather.set_client(server.client(FAKE_KEY))
    yield server
    weather.set_client(None)


@pytest.fixture
def api(fixture_weather):
    with TestClient(app) as client:
        yield client


@pytest.fixture
def user_headers():
    return {"X-User-Id": f"user-{uuid.uuid4().hex[:8]}", "X-User-Timezone": "America/Los_Angeles"}


@pytest.fixture(autouse=True)
def _reset_assistant():
    llm.set_provider(None)
    llm.limiter.reset()
    yield
    llm.set_provider(None)
    google_calendar.set_transport(None)


@pytest.fixture(autouse=True)
def _no_real_open_meteo():
    """The Open-Meteo Forecast API is never contacted in tests (FixtureOpenMeteo stands in)."""
    import httpx

    weather.set_open_meteo(weather.OpenMeteoClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, json={"error": True, "reason": "fixture: no network"})),
        max_retries=0, min_interval=0.0))
    yield
    weather.set_open_meteo(None)


@pytest.fixture
def open_meteo(monkeypatch):
    """Open-Meteo as the primary forecast provider, served by FixtureOpenMeteo."""
    from backend.config import get_settings

    from .fixtures import FixtureOpenMeteo

    server = FixtureOpenMeteo()
    monkeypatch.setattr(get_settings(), "forecast_provider", "open-meteo")
    weather.set_open_meteo(server.client())
    yield server
    weather.set_open_meteo(None)


@pytest.fixture(autouse=True)
def _no_real_ensemble():
    """Open-Meteo is never contacted in tests; tests that need members install FakeEnsemble."""
    import httpx

    from backend.services import ensemble

    ensemble.set_transport(httpx.MockTransport(lambda r: httpx.Response(404, json={"reason": "fixture: no ensemble"})))
    yield
    ensemble.set_transport(None)


@pytest.fixture(autouse=True)
def _no_real_radar():
    """NOAA MRMS is never contacted in tests; radar tests install FixtureRadarProvider frames."""
    from backend.services.radar import provider

    provider.set_provider(provider.FixtureRadarProvider(error="fixture: radar disabled in tests"))
    yield
    provider.set_provider(None)
