from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from backend.schemas import PreferredConditions, WeatherLimits
from backend.services import candidates as cand
from backend.services.weather import normalize_forecast

from .fixtures import TZ, make_forecast

ZONE = ZoneInfo(TZ)
DAY = date(2026, 6, 3)  # a Wednesday, no DST change


@dataclass
class Rule:
    weekday: int
    start_local: str
    end_local: str


@dataclass
class Exc:
    date: date
    start_local: str
    end_local: str
    kind: str


def every_day(start="06:00", end="20:00"):
    return [Rule(d, start, end) for d in range(7)]


def gen(forecast, rules=None, exceptions=(), duration=30, limits=None, preferred=None, now=None, step=15, before=0, after=0, horizon=None):
    days = len(forecast["days"])
    if now is None:  # local midnight of the first fixture day, so every window is in the future
        now = datetime.fromisoformat(forecast["days"][0]["date"]).replace(tzinfo=ZONE)
    return cand.generate(
        forecast, rules or every_day(), list(exceptions), duration, limits or WeatherLimits(), preferred or PreferredConditions(),
        step, now, horizon or days, before, after,
    )


def local(c, key="start_local"):
    return datetime.fromisoformat(c.display[key]).strftime("%H:%M")


def test_windows_respect_availability_daylight_and_stride():
    fc = normalize_forecast(make_forecast(DAY, 1))
    out = gen(fc)
    starts = [local(c) for c in out]
    assert starts[0] == "07:00" and starts[-1] == "16:30"  # daylight 07:00–17:00, 30-min runs
    assert all(int(s[3:]) % 15 == 0 for s in starts)
    assert len(out) == (16 * 60 + 30 - 7 * 60) // 15 + 1


def test_blocked_exception_and_buffers():
    fc = normalize_forecast(make_forecast(DAY, 1))
    out = gen(fc, exceptions=[Exc(DAY, "10:00", "12:00", "blocked")], before=20, after=10)
    for c in out:
        busy0 = datetime.fromtimestamp(c.busy_start, ZONE)
        busy1 = datetime.fromtimestamp(c.busy_end, ZONE)
        assert busy1.hour * 60 + busy1.minute <= 10 * 60 or busy0.hour * 60 + busy0.minute >= 12 * 60
        assert c.busy_start == c.start_epoch - 20 * 60 and c.busy_end == c.end_epoch + 10 * 60


def test_hard_limit_checked_over_the_whole_interval():
    def shower(dt, v):
        if dt.hour == 11:
            v["chance_of_rain"] = 90

    fc = normalize_forecast(make_forecast(DAY, 1, override=shower))
    by_start = {local(c): c for c in gen(fc, duration=60)}
    assert not by_start["10:15"].eligible  # 10:15–11:15 overlaps the 11:00 hour
    assert "rain chance 90% > 40%" in by_start["10:15"].violations[0]
    assert by_start["09:45"].eligible  # ends 10:45
    assert by_start["12:00"].eligible


def test_gust_and_precip_limits_and_missing_indicators():
    fc = normalize_forecast(make_forecast(DAY, 1, drop_keys=("uv",)))
    limits = WeatherLimits(max_gust_kph=10, max_precip_mm=5)
    c = gen(fc, limits=limits)[0]
    assert any("gusts" in v for v in c.violations)
    assert c.features["uv_missing"] == 1.0 and c.features["gust_missing"] == 0.0


def test_tentative_days_never_get_weather_limits():
    def stormy(dt, v):
        v.update(chance_of_rain=95, chance_of_snow=80, wind_kph=70, feelslike_c=-10)

    fc = normalize_forecast(make_forecast(DAY, 1, override=stormy))
    out = gen(fc, horizon=3)
    tentative = [c for c in out if c.display["provisional"]]
    assert tentative and all(c.eligible for c in tentative)  # regression: used to apply snow/wind/temp
    assert all(c.features["forecast_available"] == 0.0 for c in tentative)
    assert not any(c.eligible for c in out if not c.display["provisional"])


def test_now_and_preparation_buffer_filter_past_windows():
    fc = normalize_forecast(make_forecast(DAY, 1))
    now = datetime(2026, 6, 3, 9, 0, tzinfo=ZONE)
    out = gen(fc, now=now, before=30)
    assert local(out[0]) == "09:30"


def test_feature_vector_shape_and_cyclical_hour():
    fc = normalize_forecast(make_forecast(DAY, 1))
    c = gen(fc)[0]
    assert set(cand.FEATURE_NAMES) == set(c.features)
    assert abs(c.features["hour_sin"] ** 2 + c.features["hour_cos"] ** 2 - 1) < 1e-4  # values rounded to 5 dp
    assert c.display["feature_schema_version"] == cand.FEATURE_SCHEMA_VERSION


def test_dst_spring_forward_skips_missing_wall_time():
    spring = date(2026, 3, 8)  # 02:00 → 03:00 in America/Los_Angeles
    fc = normalize_forecast(make_forecast(spring, 1))
    assert len(fc["days"][0]["hours"]) == 23
    out = gen(fc, rules=every_day("00:00", "24:00"), limits=WeatherLimits(require_daylight=False), duration=30, step=30)
    starts = [local(c) for c in out]
    assert "02:00" not in starts and "02:30" not in starts and "03:00" in starts
    for c in out:  # durations are real elapsed time
        assert c.end_epoch - c.start_epoch == 30 * 60


def test_dst_fall_back_uses_first_occurrence():
    fall = date(2026, 11, 1)  # 02:00 → 01:00
    fc = normalize_forecast(make_forecast(fall, 1))
    assert len(fc["days"][0]["hours"]) == 25
    out = gen(fc, rules=every_day("00:00", "24:00"), limits=WeatherLimits(require_daylight=False), duration=30, step=30)
    one_thirty = [c for c in out if local(c) == "01:30"]
    assert len(one_thirty) == 1
    assert datetime.fromtimestamp(one_thirty[0].start_epoch, ZONE).utcoffset().total_seconds() == -7 * 3600  # PDT


def test_local_datetime_detects_gap():
    assert cand.local_datetime(date(2026, 3, 8), 150, ZONE) is None
    assert cand.local_datetime(date(2026, 3, 8), 180, ZONE).hour == 3
