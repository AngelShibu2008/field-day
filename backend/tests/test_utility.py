import math

import pytest

from backend.schemas import PreferredConditions
from backend.services import utility as u


def features(**over):
    base = {
        "temp_comfort": 1.0, "feelslike_mean_c": 15.0, "rain_chance_max": 0, "snow_chance_max": 0,
        "precip_mm_total": 0.0, "precip_mm_missing": 0.0, "wind_kph_max": 0.0, "gust_kph_max": 0.0,
        "gust_missing": 0.0, "daylight_margin_min": 120, "daylight_missing": 0.0,
        "in_preferred_time": 1.0, "forecast_available": 1.0,
    }
    base.update(over)
    return base


def test_temperature_comfort_is_gaussian_around_ideal():
    p = PreferredConditions(ideal_temp_min_c=10, ideal_temp_max_c=20)
    assert u.temperature_comfort(15, p) == pytest.approx(1.0)
    sigma = u.temperature_tolerance(p)  # 8
    assert u.temperature_comfort(15 + sigma, p) == pytest.approx(math.exp(-0.5))
    assert u.temperature_comfort(5, p) == pytest.approx(u.temperature_comfort(25, p))


def test_utility_decreases_with_rain_and_wind():
    p = PreferredConditions()
    dry = u.utility(features(), p).total
    wet = u.utility(features(rain_chance_max=60), p).total
    windy = u.utility(features(wind_kph_max=40), p).total
    assert dry > wet and dry > windy
    assert 0.0 <= wet <= 1.0


def test_contributions_sum_to_total_exactly():
    p = PreferredConditions(preferred_times=["morning"])
    r = u.utility(features(rain_chance_max=30, wind_kph_max=12, temp_comfort=0.7), p)
    assert sum(c.contribution for c in r.components) == pytest.approx(r.total)


def test_tentative_windows_are_neutral_and_discounted():
    p = PreferredConditions()
    r = u.utility(features(forecast_available=0.0, rain_chance_max=100), p)
    weather = [c for c in r.components if c.name in ("temperature", "precipitation", "wind")]
    assert all(not c.known and c.score == u.NEUTRAL for c in weather)
    assert r.confidence == u.TENTATIVE_CONFIDENCE


def test_activity_profile_changes_wind_sensitivity():
    p = PreferredConditions()
    windy = features(wind_kph_max=35)
    assert u.utility(windy, p, "cycle").total < u.utility(windy, p, "run").total


def test_time_preference_ignored_when_unset():
    p = PreferredConditions(preferred_times=[])
    assert u.utility(features(in_preferred_time=0.0), p).total == pytest.approx(u.utility(features(in_preferred_time=1.0), p).total)
