"""Layer A ranking: a transparent, nonlinear deterministic utility.

Each candidate gets component scores in [0, 1] from normalized transformations (never raw
weather values multiplied together):

    temperature  s_T = exp(-(T_feels − T_ideal)² / (2σ²))
    precipitation s_P = (1 − p) · exp(−mm / 2)        p = max(rain, snow) probability
    wind          s_W = 1 / (1 + (max(wind, gust·0.7) / 25)²)
    daylight      s_D = min(1, margin / 60)            margin = minutes to sunrise/sunset
    time of day   s_H = 1 if in a preferred bucket, 0.25 otherwise (1 when none set)

Utility U = Σ wᵢ sᵢ / Σ wᵢ, with weights from the user's preferences scaled by an activity
profile. Because U is a weighted mean, each feature's contribution wᵢ sᵢ / Σ wᵢ is exact and
the contributions sum to U; explanations use them directly.

Days past the forecast (tentative) have no weather; their weather components are reported as
unknown and set to a neutral 0.5, and their utility is multiplied by a documented confidence
factor so forecast-backed windows win ties.
"""

import math
from dataclasses import dataclass
from typing import Any

from ..schemas import PreferredConditions

UTILITY_VERSION = 1
TENTATIVE_CONFIDENCE = 0.6  # utility multiplier for days without a forecast yet
NEUTRAL = 0.5

# Activity-specific weight multipliers (cycling is wind-sensitive; walking cares less about heat).
ACTIVITY_PROFILES: dict[str, dict[str, float]] = {
    "run": {"temperature": 1.0, "precipitation": 1.0, "wind": 1.0, "daylight": 1.0, "time_of_day": 1.0},
    "walk": {"temperature": 0.8, "precipitation": 1.0, "wind": 0.7, "daylight": 1.0, "time_of_day": 1.0},
    "cycle": {"temperature": 0.9, "precipitation": 1.2, "wind": 1.6, "daylight": 1.2, "time_of_day": 1.0},
}

LABELS = {
    "temperature": "Temperature comfort",
    "precipitation": "Low chance of rain or snow",
    "wind": "Calm wind",
    "daylight": "Daylight margin",
    "time_of_day": "Preferred time of day",
}


def temperature_tolerance(preferred: PreferredConditions) -> float:
    if preferred.temp_tolerance_c:
        return preferred.temp_tolerance_c
    return max((preferred.ideal_temp_max_c - preferred.ideal_temp_min_c) / 2 + 3.0, 1.0)


def temperature_comfort(feels_c: float, preferred: PreferredConditions) -> float:
    ideal = (preferred.ideal_temp_min_c + preferred.ideal_temp_max_c) / 2
    sigma = temperature_tolerance(preferred)
    return math.exp(-((feels_c - ideal) ** 2) / (2 * sigma**2))


def precipitation_score(prob_pct: float, precip_mm: float | None) -> float:
    p = min(max(prob_pct, 0.0), 100.0) / 100
    mm = precip_mm or 0.0
    return (1 - p) * math.exp(-mm / 2)


def wind_score(wind_kph: float, gust_kph: float | None) -> float:
    effective = max(wind_kph, 0.7 * gust_kph) if gust_kph is not None else wind_kph
    return 1 / (1 + (effective / 25) ** 2)


def daylight_score(margin_min: float | None) -> float:
    if margin_min is None:
        return NEUTRAL
    return min(max(margin_min, 0.0) / 60, 1.0)


@dataclass
class Component:
    name: str
    score: float
    weight: float
    contribution: float  # weight · score / Σ weight
    known: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": LABELS[self.name],
            "score": round(self.score, 4),
            "weight": round(self.weight, 4),
            "contribution": round(self.contribution, 4),
            "known": self.known,
        }


@dataclass
class UtilityResult:
    total: float  # in [0, 1]; includes the tentative confidence factor
    components: list[Component]
    confidence: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": UTILITY_VERSION,
            "total": round(self.total, 4),
            "confidence": self.confidence,
            "components": [c.as_dict() for c in self.components],
        }


def weights_for(preferred: PreferredConditions, activity: str) -> dict[str, float]:
    profile = ACTIVITY_PROFILES.get(activity, ACTIVITY_PROFILES["run"])
    base = {
        "temperature": preferred.temp_weight,
        "precipitation": preferred.rain_weight,
        "wind": preferred.wind_weight,
        "daylight": preferred.daylight_weight,
        "time_of_day": preferred.time_weight if preferred.preferred_times else 0.0,
    }
    return {k: v * profile[k] for k, v in base.items()}


def utility(features: dict[str, float], preferred: PreferredConditions, activity: str = "run") -> UtilityResult:
    forecast = bool(features.get("forecast_available", 1.0))
    weights = weights_for(preferred, activity)
    comfort = features.get("temp_comfort")
    if comfort is None:  # feature schema v1 snapshots (older plans)
        comfort = temperature_comfort(features["feelslike_mean_c"], preferred)
    scores = {
        "temperature": (comfort, forecast),
        "precipitation": (
            precipitation_score(
                features["precip_prob_fused"] if features.get("precip_prob_fused") is not None
                else max(features["rain_chance_max"], features["snow_chance_max"]),
                None if features.get("precip_mm_missing") else features.get("precip_mm_total"),
            ),
            forecast,
        ),
        "wind": (
            wind_score(features["wind_kph_max"], None if features.get("gust_missing") else features.get("gust_kph_max")),
            forecast,
        ),
        "daylight": (
            daylight_score(None if features.get("daylight_missing") else features.get("daylight_margin_min")),
            not features.get("daylight_missing"),
        ),
        "time_of_day": (1.0 if features["in_preferred_time"] else 0.25, True),
    }
    total_weight = sum(weights.values()) or 1.0
    components = []
    for name, (score, known) in scores.items():
        s = score if known else NEUTRAL
        components.append(Component(name, s, weights[name], weights[name] * s / total_weight, known))
    raw = sum(c.contribution for c in components)
    confidence = 1.0 if forecast else TENTATIVE_CONFIDENCE
    return UtilityResult(total=raw * confidence, components=components, confidence=confidence)


class UtilityRanker:
    """Shared ranker interface: `score(features, preferred) -> list[float]`."""

    name = "utility-v1"
    model_version_id: int | None = None

    def __init__(self, activity: str = "run"):
        self.activity = activity

    def score(self, features: list[dict[str, float]], preferred: PreferredConditions) -> list[float]:
        return [utility(f, preferred, self.activity).total for f in features]
