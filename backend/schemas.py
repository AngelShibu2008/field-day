"""Request/response bodies and the preference models stored as JSON."""

import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

HHMM = r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$"
TimeOfDay = Literal["morning", "midday", "afternoon", "evening"]


def hhmm_to_minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


# ── Weather limits (hard) and preferred conditions (soft) ───────────────────


class WeatherLimits(BaseModel):
    """A window that breaks any of these is ineligible."""

    max_rain_chance: int = Field(40, ge=0, le=100)
    max_snow_chance: int = Field(20, ge=0, le=100)
    max_wind_kph: float = Field(30, ge=0)
    min_feelslike_c: float = 0
    max_feelslike_c: float = 32
    require_daylight: bool = True
    max_gust_kph: float | None = Field(None, ge=0, description="None = no gust limit")
    max_precip_mm: float | None = Field(
        None, ge=0, description="Max expected precipitation over the session; None = no limit"
    )


class PreferredConditions(BaseModel):
    """Soft preferences used by the deterministic utility (services/utility.py)."""

    ideal_temp_min_c: float = 10
    ideal_temp_max_c: float = 20
    # σ of the Gaussian comfort curve around the middle of the ideal range. None → derived as
    # half the range width + 3 °C, so a 10–20 °C range has σ = 8 °C.
    temp_tolerance_c: float | None = Field(None, gt=0)
    preferred_times: list[TimeOfDay] = []
    temp_weight: float = Field(1.0, ge=0)
    rain_weight: float = Field(1.0, ge=0)
    wind_weight: float = Field(0.5, ge=0)
    time_weight: float = Field(0.75, ge=0)
    daylight_weight: float = Field(0.25, ge=0)


class PreferencesIn(BaseModel):
    limits: WeatherLimits = WeatherLimits()
    preferred: PreferredConditions = PreferredConditions()


class PreferencesOut(PreferencesIn):
    location_id: int


# ── Users / locations ──────────────────────────────────────────────────────


class UserOut(BaseModel):
    id: int
    auth_subject: str
    email: str | None
    display_name: str | None = None
    timezone: str


class UserUpdate(BaseModel):
    email: str | None = None
    display_name: str | None = Field(default=None, max_length=120)
    timezone: str | None = None


class LocationCreate(BaseModel):
    """Pass `weatherapi_id` from /api/locations/search, or any WeatherAPI query (city, "lat,lon")."""

    weatherapi_id: int | None = None
    query: str | None = None

    @model_validator(mode="after")
    def _one_of(self):
        if self.weatherapi_id is None and not (self.query and self.query.strip()):
            raise ValueError("Provide weatherapi_id or query")
        return self


class LocationOut(BaseModel):
    id: int
    name: str
    region: str | None
    country: str | None
    lat: float
    lon: float
    timezone: str


# ── Availability / goals ───────────────────────────────────────────────────


class _Interval(BaseModel):
    start_local: str = Field(pattern=HHMM)
    end_local: str = Field(pattern=HHMM)

    @model_validator(mode="after")
    def _ordered(self):
        if hhmm_to_minutes(self.end_local) <= hhmm_to_minutes(self.start_local):
            raise ValueError("end_local must be after start_local")
        return self


class AvailabilityRuleIn(_Interval):
    weekday: int = Field(ge=0, le=6, description="0 = Monday")


class AvailabilityRuleOut(AvailabilityRuleIn):
    id: int


class AvailabilityExceptionIn(_Interval):
    date: dt.date
    kind: Literal["available", "blocked"]
    note: str | None = None


class AvailabilityExceptionOut(AvailabilityExceptionIn):
    id: int
    source: str = "manual"
    calendar_id: str | None = None
    title: str | None = None
    start_epoch: int | None = None
    end_epoch: int | None = None
    all_day: bool = False
    blocking: bool = True
    excluded: bool = False
    status_detail: str | None = None
    recurring: bool = False

    @model_validator(mode="before")
    @classmethod
    def _from_row(cls, v):
        if hasattr(v, "__table__"):
            d = {c.name: getattr(v, c.name) for c in v.__table__.columns}
            d["recurring"] = bool(d.get("recurring_event_id"))
            for k in ("source", "all_day", "blocking", "excluded"):
                if d.get(k) is None:
                    d.pop(k)
            return d
        return v


class ExceptionPatch(BaseModel):
    excluded: bool = Field(description="True = ignore this commitment when scheduling")


class AvailabilityOut(BaseModel):
    rules: list[AvailabilityRuleOut]
    exceptions: list[AvailabilityExceptionOut]


class GoalIn(BaseModel):
    activity: str = "run"
    duration_minutes: int = Field(ge=5, le=600)
    sessions_per_week: int = Field(ge=1, le=21)
    separate_days: bool = True
    min_gap_minutes: int = Field(0, ge=0, description="Minimum recovery between sessions")
    prep_minutes: int = Field(0, ge=0, le=240, description="Getting ready, before travel")
    travel_minutes: int = Field(0, ge=0, le=240, description="Travel each way")
    max_sessions_per_day: int | None = Field(
        None, ge=1, le=10, description="None → 1 when separate_days, otherwise unlimited"
    )
    label: str | None = Field(None, max_length=64, description="Display name (e.g. for a custom activity)")
    location_id: int | None = Field(None, description="Where this activity happens; default: current location")
    priority: int = Field(2, ge=1, le=3, description="1 low · 2 normal · 3 high (filled first)")
    limits_override: dict | None = Field(None, description="Per-activity hard limits (WeatherLimits fields)")
    preferred_override: dict | None = Field(None, description="Per-activity soft preferences (PreferredConditions fields)")

    @field_validator("activity")
    @classmethod
    def _activity(cls, v: str) -> str:
        from .services.activities import normalize

        return normalize(v)

    @field_validator("limits_override")
    @classmethod
    def _limits(cls, v):
        if v is None:
            return None
        WeatherLimits(**v)  # validates the given fields; only these override the location's limits
        return v

    @field_validator("preferred_override")
    @classmethod
    def _preferred(cls, v):
        if v is None:
            return None
        PreferredConditions(**v)
        return v


class GoalPatch(BaseModel):
    activity: str | None = None
    duration_minutes: int | None = Field(None, ge=5, le=600)
    sessions_per_week: int | None = Field(None, ge=1, le=21)
    separate_days: bool | None = None
    min_gap_minutes: int | None = Field(None, ge=0)
    prep_minutes: int | None = Field(None, ge=0, le=240)
    travel_minutes: int | None = Field(None, ge=0, le=240)
    max_sessions_per_day: int | None = Field(None, ge=1, le=10)
    label: str | None = Field(None, max_length=64)
    location_id: int | None = None
    priority: int | None = Field(None, ge=1, le=3)
    limits_override: dict | None = None
    preferred_override: dict | None = None
    active: bool | None = None

    @field_validator("activity")
    @classmethod
    def _activity(cls, v):
        from .services.activities import normalize

        return None if v is None else normalize(v)


class GoalOut(GoalIn):
    id: int
    active: bool
    activity_label: str | None = None

    @model_validator(mode="after")
    def _label(self):
        from .services.activities import label

        self.activity_label = self.label or label(self.activity)
        return self


# ── Plans ──────────────────────────────────────────────────────────────────


class CandidatesIn(BaseModel):
    location_id: int
    goal_id: int
    limit: int = Field(50, ge=1, le=500)
    include_ineligible: bool = False


class GeneratePlanIn(BaseModel):
    location_id: int
    goal_id: int
    goal_ids: list[int] | None = Field(None, max_length=10, description="Further goals to optimize jointly with goal_id")
    refresh_weather: bool = False
    profile: Literal["balanced", "weather_first", "convenience_first", "reliability_first", "stability_first"] = "balanced"


class ReplanIn(BaseModel):
    expected_version: int | None = Field(None, description="The plan version the client saw; 409 if it changed")
    idempotency_key: str | None = Field(None, max_length=64)
    trigger: Literal["manual", "forecast", "radar", "calendar", "session", "preferences"] = "manual"
    repair_locks: bool = Field(False, description="Explicitly allow unlocking the fewest locked runs if they conflict")


class SessionUpdate(BaseModel):
    candidate_id: int | None = Field(None, description="Swap to another candidate in the plan")
    locked: bool | None = None
    override: bool = Field(False, description="Allow a window outside the user's own weather limits (never safety limits)")


class SessionCreate(BaseModel):
    candidate_id: int = Field(description="Candidate window in this plan to add as a run")
    override: bool = Field(False, description="Allow a window outside the user's own weather limits (never safety limits)")


class FeedbackIn(BaseModel):
    candidate_id: int
    rating: int = Field(ge=0, le=4)
    reason: str | None = Field(None, max_length=1000)
