"""NOAA National Weather Service active alerts (api.weather.gov, US locations only).

`GET /alerts/active?point=LAT,LON` returns GeoJSON features whose `properties` carry the alert
event, severity, certainty, urgency and validity times. NWS requires an identifying User-Agent
(`NWS_USER_AGENT`, e.g. "sunpocket (you@example.com)"); without one this provider reports
itself unavailable instead of guessing. Absence of an alert never means conditions are safe.
"""

from typing import Any

import httpx

from ..config import get_settings

BASE = "https://api.weather.gov"
NOTE = "No active alert does not guarantee safe outdoor conditions."

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    global _transport
    _transport = transport


def active_alerts(lat: float, lon: float) -> dict[str, Any]:
    agent = get_settings().nws_user_agent.strip()
    if not agent:
        return {"available": False, "provider": "nws", "reason": "NWS_USER_AGENT is not set, so NWS alerts are off."}
    try:
        with httpx.Client(timeout=10.0, transport=_transport) as http:
            resp = http.get(
                f"{BASE}/alerts/active",
                params={"point": f"{lat:.4f},{lon:.4f}"},
                headers={"User-Agent": agent, "Accept": "application/geo+json"},
            )
    except httpx.HTTPError as exc:
        return {"available": False, "provider": "nws", "reason": f"NWS unreachable ({type(exc).__name__})"}
    if resp.status_code in (400, 404):
        return {"available": False, "provider": "nws", "reason": "NWS covers US locations only."}
    if resp.status_code != 200:
        return {"available": False, "provider": "nws", "reason": f"NWS returned {resp.status_code}"}
    alerts = []
    for feature in resp.json().get("features", []):
        p = feature.get("properties") or {}
        alerts.append({
            "event": p.get("event"),
            "severity": p.get("severity"),
            "certainty": p.get("certainty"),
            "urgency": p.get("urgency"),
            "headline": p.get("headline"),
            "onset": p.get("onset") or p.get("effective"),
            "ends": p.get("ends") or p.get("expires"),
            "area": p.get("areaDesc"),
        })
    return {"available": True, "provider": "nws", "alerts": alerts, "note": NOTE}
