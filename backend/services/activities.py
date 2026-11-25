"""Activity catalog: predefined activities plus free-text custom ones.

Each predefined activity has a weather-weight profile (multipliers on the user's soft weights),
defaults for duration / frequency / recovery, and whether daylight matters. These are documented
starting points, not learned facts; the Bayesian model then learns per-activity preferences.
A custom activity (any other text) uses the neutral profile (all multipliers 1) and its own
learned posterior, keyed by the normalized name.
"""

from __future__ import annotations

import re
from typing import Any

NEUTRAL = {"temperature": 1.0, "precipitation": 1.0, "wind": 1.0, "daylight": 1.0, "time_of_day": 1.0}

CATALOG: dict[str, dict[str, Any]] = {
    "run": {"label": "Running", "profile": NEUTRAL, "duration": 45, "per_week": 3, "recovery": 600, "separate_days": True},
    "walk": {"label": "Walking", "profile": {**NEUTRAL, "temperature": 0.8, "wind": 0.7}, "duration": 30, "per_week": 5,
             "recovery": 0, "separate_days": False},
    "cycle": {"label": "Cycling", "profile": {**NEUTRAL, "temperature": 0.9, "precipitation": 1.2, "wind": 1.6, "daylight": 1.2},
              "duration": 60, "per_week": 3, "recovery": 600, "separate_days": True},
    "hike": {"label": "Hiking", "profile": {**NEUTRAL, "precipitation": 1.3, "wind": 1.1, "daylight": 1.5}, "duration": 150,
             "per_week": 1, "recovery": 1440, "separate_days": True},
    "tennis": {"label": "Tennis", "profile": {**NEUTRAL, "precipitation": 1.5, "wind": 1.8, "temperature": 1.1}, "duration": 60,
               "per_week": 2, "recovery": 720, "separate_days": True},
    "workout": {"label": "Outdoor workout", "profile": {**NEUTRAL, "wind": 0.8}, "duration": 40, "per_week": 3, "recovery": 600,
                "separate_days": True},
    "photography": {"label": "Photography", "profile": {**NEUTRAL, "temperature": 0.5, "precipitation": 1.4, "wind": 0.8,
                                                         "daylight": 1.6, "time_of_day": 1.3},
                    "duration": 60, "per_week": 2, "recovery": 0, "separate_days": False},
}
ALIASES = {"running": "run", "jog": "run", "jogging": "run", "walking": "walk", "biking": "cycle", "bike": "cycle",
           "cycling": "cycle", "hiking": "hike", "outdoor workout": "workout", "workout outdoors": "workout",
           "photo": "photography", "photo walk": "photography"}


def normalize(activity: str | None) -> str:
    """Canonical key for predefined activities; a cleaned lowercase name for custom ones."""
    a = re.sub(r"\s+", " ", (activity or "run").strip().lower())[:64] or "run"
    return ALIASES.get(a, a)


def info(activity: str | None) -> dict[str, Any]:
    key = normalize(activity)
    base = CATALOG.get(key)
    if base:
        return {"key": key, "custom": False, **base}
    return {"key": key, "custom": True, "label": key.capitalize(), "profile": NEUTRAL, "duration": 60, "per_week": 2,
            "recovery": 0, "separate_days": True}


def profile(activity: str | None) -> dict[str, float]:
    return info(activity)["profile"]


def label(activity: str | None) -> str:
    return info(activity)["label"]


def catalog() -> list[dict[str, Any]]:
    return [{"key": k, "label": v["label"], "default_duration_minutes": v["duration"], "default_sessions_per_week": v["per_week"],
             "default_recovery_minutes": v["recovery"], "default_separate_days": v["separate_days"], "weather_profile": v["profile"]}
            for k, v in CATALOG.items()]
