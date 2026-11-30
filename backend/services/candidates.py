"""Candidate generator: exercise windows that fit availability, with a weather feature snapshot.

Pipeline per local day:
  availability = merge(weekly rules ∪ "available" exceptions) − "blocked" exceptions
  usable       = shrink(availability, before = prep + travel, after = travel)
  exercise     = clip(usable, sunrise, sunset)            if daylight is required
  windows      = every `stride` minutes, duration fits, starts after now + before buffer

Single-session hard constraints (weather limits, daylight) are checked over the *whole*
interval here; constraints between sessions (overlap, recovery, daily limits, weekly goal)
belong to the optimizer. Windows that break a limit are kept but marked ineligible so the
UI can explain "why not then".

Days past the provider's forecast are *tentative*: weather limits are not evaluated (there is
no forecast to evaluate them on) and nothing about their weather is invented. Their
placeholder hour values exist only so feature vectors have a fixed shape; utility scoring
treats them as unknown (see utility.py).
"""

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from ..schemas import PreferredConditions, WeatherLimits, hhmm_to_minutes
from . import intervals
from .utility import temperature_comfort

FEATURE_SCHEMA_VERSION = 2

# Order matters: this is the vector layout for learned rankers. Missing values are 0 with a
# matching *_missing indicator.
FEATURE_NAMES: list[str] = [
    "temp_mean_c",
    "feelslike_mean_c",
    "feelslike_min_c",
    "feelslike_max_c",
    "temp_comfort",
    "rain_chance_max",
    "snow_chance_max",
    "precip_mm_total",
    "precip_mm_missing",
    "wind_kph_max",
    "gust_kph_max",
    "gust_missing",
    "humidity_mean",
    "humidity_missing",
    "uv_max",
    "uv_missing",
    "hour_sin",
    "hour_cos",
    "start_hour_local",
    "weekday",
    "days_ahead",
    "minutes_after_sunrise",
    "minutes_before_sunset",
    "daylight_margin_min",
    "daylight_missing",
    "ideal_temp_distance_c",
    "in_preferred_time",
    "has_time_preference",
    "duration_minutes",
    "forecast_available",
]

TIME_BUCKETS: dict[str, tuple[int, int]] = {
    "morning": (5 * 60, 11 * 60),
    "midday": (11 * 60, 14 * 60),
    "afternoon": (14 * 60, 17 * 60),
    "evening": (17 * 60, 21 * 60),
}

Interval = tuple[int, int]  # minutes since local midnight


class _IntervalRow(Protocol):
    start_local: str
    end_local: str


@dataclass
class CandidateDraft:
    start_epoch: int
    end_epoch: int
    features: dict[str, float]
    display: dict[str, Any]
    eligible: bool
    violations: list[str] = field(default_factory=list)
    forced: bool = False  # locked by the user; always kept

    @property
    def busy_start(self) -> int:
        return int(self.display.get("busy_start_epoch", self.start_epoch))

    @property
    def busy_end(self) -> int:
        return int(self.display.get("busy_end_epoch", self.end_epoch))


# ── Availability ───────────────────────────────────────────────────────────


def _span(row: _IntervalRow) -> Interval:
    return hhmm_to_minutes(row.start_local), hhmm_to_minutes(row.end_local)


def daily_availability(
    day: date, rules: list[Any], exceptions: list[Any], busy: list[Interval] = ()
) -> list[Interval]:
    """Manual availability for `day` minus blocked exceptions and calendar busy minutes."""
    base = [_span(r) for r in rules if r.weekday == day.weekday()]
    base += [_span(e) for e in exceptions if e.date == day and e.kind == "available"]
    cuts = [_span(e) for e in exceptions if e.date == day and e.kind == "blocked"] + list(busy)
    return intervals.subtract(base, cuts)


def busy_minutes_for_day(busy: list[tuple[int, int]], day, tz: ZoneInfo) -> list[tuple[int, int]]:
    """UTC busy epochs → wall-clock minute intervals on local `day` (0–1440)."""
    midnight = datetime.combine(day, time(0), tzinfo=tz)
    next_midnight = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
    lo, hi = int(midnight.timestamp()), int(next_midnight.timestamp())

    def wall_minutes(epoch: int, round_up: bool) -> int:
        t = datetime.fromtimestamp(epoch, tz)
        return t.hour * 60 + t.minute + (1 if round_up and t.second else 0)

    out = []
    for s, e in busy:
        if e <= lo or s >= hi:
            continue
        end_min = 1440 if e >= hi else wall_minutes(e, round_up=True)  # busy until the end of that minute
        out.append((wall_minutes(max(s, lo), round_up=False), end_min))
    return intervals.merge(out)


def _astro_minutes(value: str) -> int | None:
    """WeatherAPI gives "06:45 AM"; polar days give "No sunrise" etc."""
    try:
        parsed = datetime.strptime(value.strip(), "%I:%M %p")
    except (ValueError, AttributeError):
        return None
    return parsed.hour * 60 + parsed.minute


def _in_buckets(minute_of_day: int, buckets: list[str]) -> bool:
    return any(TIME_BUCKETS[b][0] <= minute_of_day < TIME_BUCKETS[b][1] for b in buckets)


def local_datetime(day: date, minute: int, tz: ZoneInfo) -> datetime | None:
    """Wall-clock `day` + `minute` in `tz`, or None if that wall time doesn't exist (DST gap).

    Ambiguous wall times (DST fall-back) resolve to the first occurrence (fold=0).
    """
    naive = datetime.combine(day, time(0)) + timedelta(minutes=minute)
    aware = naive.replace(tzinfo=tz)
    if datetime.fromtimestamp(aware.timestamp(), tz).replace(tzinfo=None) != naive:
        return None
    return aware


# ── Window evaluation ──────────────────────────────────────────────────────


# ── Safety limits ──────────────────────────────────────────────────────────
# Mandatory: fixed thresholds that no user setting or manual pick can override, unlike the user's
# own weather limits (rain, wind, temperature, daylight), which are preferences the user may
# override for a session they choose by hand, after a warning.
SAFETY_FEELS_HOT_C = 40.0  # extreme heat stress
SAFETY_FEELS_COLD_C = -25.0  # frostbite risk within minutes
SAFETY_WIND_KPH = 60.0  # gale-force sustained wind
SAFETY_GUST_KPH = 80.0  # damaging gusts


def safety_hazards(features: dict[str, Any], condition_texts: list[str] | None = None) -> list[str]:
    """Hazards that make a window unsafe regardless of the user's limits (empty if none)."""
    out: list[str] = []
    if any("thunder" in (t or "").lower() for t in condition_texts or []):
        out.append("thunderstorm forecast")
    if features.get("feelslike_max_c", 0) > SAFETY_FEELS_HOT_C:
        out.append(f"extreme heat (feels like {features['feelslike_max_c']:.0f}°C)")
    if features.get("feelslike_min_c", 0) < SAFETY_FEELS_COLD_C:
        out.append(f"extreme cold (feels like {features['feelslike_min_c']:.0f}°C)")
    if features.get("wind_kph_max", 0) > SAFETY_WIND_KPH:
        out.append(f"dangerous wind ({features['wind_kph_max']:.0f} kph)")
    if features.get("gust_kph_max", 0) > SAFETY_GUST_KPH:
        out.append(f"dangerous gusts ({features['gust_kph_max']:.0f} kph)")
    return out


def hazards_of(candidate: Any) -> list[str]:
    """Stored hazards, or (for windows evaluated before this existed) ones derivable from features."""
    display = candidate.display or {}
    if "safety" in display:
        return list(display["safety"])
    if display.get("provisional"):
        return []
    return safety_hazards(candidate.features or {})


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def evaluate_window(
    day: dict[str, Any],
    start_epoch: int,
    end_epoch: int,
    tz: ZoneInfo,
    today: date,
    limits: WeatherLimits,
    preferred: PreferredConditions,
    before_min: int = 0,
    after_min: int = 0,
) -> CandidateDraft | None:
    """Features + single-session hard constraints for one window.

    Every forecast hour that overlaps [start, end) counts, so a short shower in the last
    15 minutes still trips the rain limit. None if the forecast doesn't cover the window.
    """
    hours = sorted((h for h in day["hours"] if h["time_epoch"] < end_epoch and h["time_epoch"] + 3600 > start_epoch),
                   key=lambda h: h["time_epoch"])
    if not hours:
        return None
    # The whole window must be covered by consecutive forecast hours: a missing hour is a gap,
    # not good weather.
    if hours[0]["time_epoch"] > start_epoch or hours[-1]["time_epoch"] + 3600 < end_epoch or any(
        b["time_epoch"] - a["time_epoch"] != 3600 for a, b in zip(hours, hours[1:])
    ):
        return None

    provisional = bool(day.get("provisional"))
    start_local = datetime.fromtimestamp(start_epoch, tz)
    end_local = datetime.fromtimestamp(end_epoch, tz)
    start_min = start_local.hour * 60 + start_local.minute
    end_min = start_min + (end_epoch - start_epoch) // 60
    sunrise = _astro_minutes(day.get("sunrise", ""))
    sunset = _astro_minutes(day.get("sunset", ""))

    feels = [h["feelslike_c"] for h in hours]
    feels_mean = _mean(feels)
    if feels_mean < preferred.ideal_temp_min_c:
        ideal_distance = preferred.ideal_temp_min_c - feels_mean
    elif feels_mean > preferred.ideal_temp_max_c:
        ideal_distance = feels_mean - preferred.ideal_temp_max_c
    else:
        ideal_distance = 0.0

    def optional(key: str) -> list[float]:
        return [h[key] for h in hours if h.get(key) is not None]

    precip, gust, humidity, uv = optional("precip_mm"), optional("gust_kph"), optional("humidity"), optional("uv")
    # Precipitation per hour × fraction of that hour inside the window.
    precip_total = sum(
        (h.get("precip_mm") or 0.0)
        * (min(h["time_epoch"] + 3600, end_epoch) - max(h["time_epoch"], start_epoch))
        / 3600
        for h in hours
    )
    angle = 2 * math.pi * (start_min / 1440)
    daylight_known = sunrise is not None and sunset is not None
    margin = min(start_min - sunrise, sunset - end_min) if daylight_known else None

    features: dict[str, float] = {
        "temp_mean_c": round(_mean([h["temp_c"] for h in hours]), 2),
        "feelslike_mean_c": round(feels_mean, 2),
        "feelslike_min_c": min(feels),
        "feelslike_max_c": max(feels),
        "temp_comfort": round(temperature_comfort(feels_mean, preferred), 4),
        "rain_chance_max": max(h["chance_of_rain"] for h in hours),
        "snow_chance_max": max(h["chance_of_snow"] for h in hours),
        "precip_mm_total": round(precip_total, 3) if precip else 0.0,
        "precip_mm_missing": float(not precip),
        "wind_kph_max": max(h["wind_kph"] for h in hours),
        "gust_kph_max": max(gust) if gust else 0.0,
        "gust_missing": float(not gust),
        "humidity_mean": round(_mean(humidity), 1) if humidity else 0.0,
        "humidity_missing": float(not humidity),
        "uv_max": max(uv) if uv else 0.0,
        "uv_missing": float(not uv),
        "hour_sin": round(math.sin(angle), 5),
        "hour_cos": round(math.cos(angle), 5),
        "start_hour_local": round(start_min / 60, 2),
        "weekday": start_local.weekday(),
        "days_ahead": (start_local.date() - today).days,
        "minutes_after_sunrise": start_min - sunrise if sunrise is not None else 0,
        "minutes_before_sunset": sunset - end_min if sunset is not None else 0,
        "daylight_margin_min": margin if margin is not None else 0,
        "daylight_missing": float(not daylight_known),
        "ideal_temp_distance_c": round(ideal_distance, 2),
        "in_preferred_time": float(_in_buckets(start_min, preferred.preferred_times)),
        "has_time_preference": float(bool(preferred.preferred_times)),
        "duration_minutes": (end_epoch - start_epoch) / 60,
        "forecast_available": float(not provisional),
    }

    violations: list[str] = []
    if not provisional:  # never apply weather limits to placeholder values
        if features["rain_chance_max"] > limits.max_rain_chance:
            violations.append(f"rain chance {features['rain_chance_max']:.0f}% > {limits.max_rain_chance}%")
        if features["snow_chance_max"] > limits.max_snow_chance:
            violations.append(f"snow chance {features['snow_chance_max']:.0f}% > {limits.max_snow_chance}%")
        if features["wind_kph_max"] > limits.max_wind_kph:
            violations.append(f"wind {features['wind_kph_max']:.0f} kph > {limits.max_wind_kph:.0f} kph")
        if limits.max_gust_kph is not None and gust and max(gust) > limits.max_gust_kph:
            violations.append(f"gusts {max(gust):.0f} kph > {limits.max_gust_kph:.0f} kph")
        if limits.max_precip_mm is not None and precip and precip_total > limits.max_precip_mm:
            violations.append(f"precipitation {precip_total:.1f} mm > {limits.max_precip_mm:.1f} mm")
        if features["feelslike_min_c"] < limits.min_feelslike_c:
            violations.append(f"feels like {features['feelslike_min_c']:.0f}°C < {limits.min_feelslike_c:.0f}°C")
        if features["feelslike_max_c"] > limits.max_feelslike_c:
            violations.append(f"feels like {features['feelslike_max_c']:.0f}°C > {limits.max_feelslike_c:.0f}°C")
    if limits.require_daylight and daylight_known and (start_min < sunrise or end_min > sunset):
        violations.append("outside daylight")
    hazards = [] if provisional else safety_hazards(features, [h.get("condition_text") for h in hours])
    violations.extend(f"unsafe: {h}" for h in hazards)

    first = hours[0]
    display = {
        "local_date": start_local.date().isoformat(),
        "start_local": start_local.isoformat(),
        "end_local": end_local.isoformat(),
        "busy_start_epoch": start_epoch - before_min * 60,
        "busy_end_epoch": end_epoch + after_min * 60,
        "condition_text": "Forecast not out yet" if provisional else first["condition_text"],
        "condition_icon": None if provisional else first["condition_icon"],
        "hours": [h["time_epoch"] for h in hours],
        "provisional": provisional,
        "safety": hazards,
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
    }
    return CandidateDraft(
        start_epoch=start_epoch,
        end_epoch=end_epoch,
        features=features,
        display=display,
        eligible=not violations,
        violations=violations,
    )


def planning_days(forecast: dict[str, Any], horizon_days: int, today: date) -> list[dict[str, Any]]:
    """Forecast days, then *tentative* days up to `horizon_days` from today.

    Open-Meteo covers the 7-day horizon; the WeatherAPI fallback (free plan) returns 3 days. Tentative
    days get placeholder hours (typical values for that hour from the forecast, used only to
    keep feature vectors well-formed) and the last known sunrise/sunset. They are flagged
    `provisional` and never checked against weather limits.
    """
    days = list(forecast["days"])
    if not days:
        return days
    tz = ZoneInfo(forecast["location"]["tz_id"])
    by_hour: dict[int, list[dict[str, Any]]] = {}
    for d in days:
        for h in d["hours"]:
            by_hour.setdefault(int(h["time"][11:13]), []).append(h)

    def avg(hour: int, key: str) -> float:
        values = [h[key] for h in by_hour.get(hour, []) if h.get(key) is not None]
        return round(sum(values) / len(values), 1) if values else 0.0

    last = days[-1]
    current = date.fromisoformat(last["date"]) + timedelta(days=1)
    end = today + timedelta(days=horizon_days - 1)
    while current <= end:
        hours = []
        for hour in range(24):
            stamp = local_datetime(current, hour * 60, tz)
            if stamp is None:  # skipped hour on a DST spring-forward day
                continue
            hours.append(
                {
                    "time_epoch": int(stamp.timestamp()),
                    "time": stamp.strftime("%Y-%m-%d %H:%M"),
                    "temp_c": avg(hour, "temp_c"),
                    "feelslike_c": avg(hour, "feelslike_c"),
                    "chance_of_rain": avg(hour, "chance_of_rain"),
                    "chance_of_snow": avg(hour, "chance_of_snow"),
                    "precip_mm": None,
                    "wind_kph": avg(hour, "wind_kph"),
                    "gust_kph": None,
                    "humidity": None,
                    "uv": None,
                    "condition_text": "Forecast not out yet",
                    "condition_icon": None,
                }
            )
        days.append(
            {
                "date": current.isoformat(),
                "sunrise": last.get("sunrise", ""),
                "sunset": last.get("sunset", ""),
                "hours": hours,
                "provisional": True,
            }
        )
        current += timedelta(days=1)
    return days


def evaluate_epoch_window(
    forecast: dict[str, Any],
    start_epoch: int,
    end_epoch: int,
    limits: WeatherLimits,
    preferred: PreferredConditions,
    now: datetime,
    horizon_days: int = 7,
    before_min: int = 0,
    after_min: int = 0,
) -> CandidateDraft | None:
    """Evaluate an arbitrary window (used for locked sessions carried into a refreshed plan)."""
    tz = ZoneInfo(forecast["location"]["tz_id"])
    local_day = datetime.fromtimestamp(start_epoch, tz).date().isoformat()
    today = now.astimezone(tz).date()
    for day in planning_days(forecast, horizon_days, today):
        if day["date"] == local_day:
            return evaluate_window(
                day, start_epoch, end_epoch, tz, today, limits, preferred, before_min, after_min
            )
    return None


def generate(
    forecast: dict[str, Any],
    rules: list[Any],
    exceptions: list[Any],
    duration_minutes: int,
    limits: WeatherLimits,
    preferred: PreferredConditions,
    step_minutes: int,
    now: datetime,
    horizon_days: int = 7,
    before_min: int = 0,
    after_min: int = 0,
    busy: list[tuple[int, int]] = (),
) -> list[CandidateDraft]:
    """All windows in the horizon. `before_min` = prep + travel, `after_min` = travel back.

    `busy` are UTC epoch intervals from a connected calendar; they are subtracted before the
    buffers are applied, so preparation and travel never overlap a calendar event.
    """
    tz = ZoneInfo(forecast["location"]["tz_id"])
    today = now.astimezone(tz).date()
    earliest_start = int(now.timestamp()) + before_min * 60
    drafts: list[CandidateDraft] = []

    for day in planning_days(forecast, horizon_days, today):
        day_date = date.fromisoformat(day["date"])
        busy_today = busy_minutes_for_day(list(busy), day_date, tz) if busy else []
        usable = intervals.shrink(daily_availability(day_date, rules, exceptions, busy_today), before_min, after_min)
        sunrise, sunset = _astro_minutes(day.get("sunrise", "")), _astro_minutes(day.get("sunset", ""))
        if limits.require_daylight and sunrise is not None and sunset is not None:
            usable = intervals.clip(usable, sunrise, sunset)

        for start_min, end_min in usable:
            minute = -(-start_min // step_minutes) * step_minutes  # snap up to the stride grid
            while minute + duration_minutes <= end_min:
                start = local_datetime(day_date, minute, tz)
                minute += step_minutes
                if start is None:
                    continue  # wall time skipped by DST
                start_epoch = int(start.timestamp())
                if start_epoch < earliest_start:
                    continue
                end_epoch = start_epoch + duration_minutes * 60
                draft = evaluate_window(
                    day, start_epoch, end_epoch, tz, today, limits, preferred, before_min, after_min
                )
                if draft:
                    drafts.append(draft)
    return drafts
