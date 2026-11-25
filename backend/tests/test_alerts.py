import httpx

from backend.config import get_settings
from backend.services import alerts


def fake(status=200, features=()):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(status, json={"type": "FeatureCollection", "features": list(features)})

    alerts.set_transport(httpx.MockTransport(handler))
    return seen


def teardown_function():
    alerts.set_transport(None)


def test_parses_alerts_and_sends_user_agent():
    seen = fake(features=[{"properties": {"event": "Wind Advisory", "severity": "Moderate", "certainty": "Likely",
                                          "urgency": "Expected", "headline": "FIXTURE wind advisory", "onset": "2026-11-25T10:00:00-08:00",
                                          "ends": "2026-11-25T18:00:00-08:00", "areaDesc": "Fixture County"}}])
    out = alerts.active_alerts(47.6062, -122.3321)
    assert out["available"] and out["alerts"][0]["event"] == "Wind Advisory" and out["note"]
    assert seen[0].headers["user-agent"] == get_settings().nws_user_agent
    assert seen[0].url.params["point"] == "47.6062,-122.3321"


def test_outside_us_and_missing_user_agent(monkeypatch):
    fake(status=404)
    assert alerts.active_alerts(51.5, -0.12)["available"] is False
    monkeypatch.setattr(get_settings(), "nws_user_agent", "")
    assert "NWS_USER_AGENT" in alerts.active_alerts(47.6, -122.3)["reason"]
