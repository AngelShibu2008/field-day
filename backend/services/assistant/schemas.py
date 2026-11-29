"""Structured-output and tool-argument models for the assistant.

Extraction models are flat and pair every value with a `*_quote` field: the exact words from the
user's message that support it. `guard.check_quotes` drops any value whose quote isn't actually
in the message, so the model can't invent preferences.
"""

from typing import Literal

from pydantic import BaseModel, Field

TimeOfDay = Literal["morning", "midday", "afternoon", "evening"]
Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class ParsedPreferences(BaseModel):
    activity: str | None = Field(None, max_length=64)
    activity_quote: str | None = None
    duration_minutes: int | None = Field(None, ge=5, le=600)
    duration_quote: str | None = None
    sessions_per_week: int | None = Field(None, ge=1, le=21)
    sessions_per_week_quote: str | None = None
    preferred_times: list[TimeOfDay] | None = None
    preferred_times_quote: str | None = None
    ideal_temp_min_c: float | None = Field(None, ge=-30, le=45)
    ideal_temp_max_c: float | None = Field(None, ge=-30, le=45)
    temperature_quote: str | None = None
    max_rain_chance: int | None = Field(None, ge=0, le=100)
    rain_quote: str | None = None
    max_wind_kph: float | None = Field(None, ge=0, le=150)
    wind_quote: str | None = None
    separate_days: bool | None = None
    separate_days_quote: str | None = None
    min_gap_minutes: int | None = Field(None, ge=0, le=10080)
    recovery_quote: str | None = None
    flexibility: Literal["fixed", "somewhat_flexible", "very_flexible"] | None = None
    flexibility_quote: str | None = None
    hard_constraints: list[str] = Field(default_factory=list, description="Exact quotes of must-have rules")
    soft_preferences: list[str] = Field(default_factory=list, description="Exact quotes of nice-to-haves")
    clarifications_needed: list[str] = Field(default_factory=list, description="Questions to ask the user")


# value field → its supporting quote field
PREFERENCE_QUOTES: dict[str, str] = {
    "activity": "activity_quote",
    "duration_minutes": "duration_quote",
    "sessions_per_week": "sessions_per_week_quote",
    "preferred_times": "preferred_times_quote",
    "ideal_temp_min_c": "temperature_quote",
    "ideal_temp_max_c": "temperature_quote",
    "max_rain_chance": "rain_quote",
    "max_wind_kph": "wind_quote",
    "separate_days": "separate_days_quote",
    "min_gap_minutes": "recovery_quote",
    "flexibility": "flexibility_quote",
}


class ParsedFeedback(BaseModel):
    category: Literal["timing", "weather", "duration", "frequency", "location", "other"]
    category_quote: str | None = None
    activity: str | None = Field(None, max_length=64)
    activity_quote: str | None = None
    time_of_day: TimeOfDay | None = None
    time_quote: str | None = None
    environmental_factor: Literal["wind", "rain", "snow", "cold", "heat", "humidity", "darkness"] | None = None
    factor_quote: str | None = None
    sentiment: Literal["positive", "negative", "neutral"]
    sentiment_quote: str | None = None
    session_reference: str | None = Field(None, description="Words that point at a session, e.g. 'Wednesday'")
    reference_quote: str | None = None


FEEDBACK_QUOTES: dict[str, str] = {
    "activity": "activity_quote",
    "time_of_day": "time_quote",
    "environmental_factor": "factor_quote",
    "session_reference": "reference_quote",
}


class ChangeRequest(BaseModel):
    """A schedule or preference change to *propose*. Applied only after user confirmation."""

    kind: Literal["move_session", "add_session", "remove_session", "update_preferences", "update_goal", "create_goal"]
    plan_id: int | None = Field(None, description="Defaults to the current accepted plan, else the newest draft")
    session_id: int | None = None
    session_weekday: Weekday | None = Field(None, description="Find the session on this weekday if no session_id")
    criterion: Literal["warmer", "drier", "calmer", "earlier", "later", "best", "specific"] = "best"
    candidate_id: int | None = Field(None, description="Required when criterion is 'specific' or kind is add_session")
    same_day: bool = True
    # update_preferences
    max_rain_chance: int | None = Field(None, ge=0, le=100)
    max_wind_kph: float | None = Field(None, ge=0, le=150)
    min_feelslike_c: float | None = Field(None, ge=-40, le=40)
    max_feelslike_c: float | None = Field(None, ge=-20, le=50)
    ideal_temp_min_c: float | None = Field(None, ge=-30, le=45)
    ideal_temp_max_c: float | None = Field(None, ge=-30, le=45)
    temp_weight: float | None = Field(None, ge=0, le=5)
    preferred_times: list[TimeOfDay] | None = None
    # update_goal / create_goal
    goal_id: int | None = Field(None, description="Goal to update; default: the goal with the same activity, else the first")
    activity: str | None = Field(None, max_length=64, description="create_goal: activity name (predefined or custom)")
    priority: int | None = Field(None, ge=1, le=3, description="1 low · 2 normal · 3 high")
    duration_minutes: int | None = Field(None, ge=5, le=600)
    sessions_per_week: int | None = Field(None, ge=1, le=21)
    separate_days: bool | None = None
    min_gap_minutes: int | None = Field(None, ge=0, le=10080)


PREFERENCE_FIELDS = {"max_rain_chance", "max_wind_kph", "min_feelslike_c", "max_feelslike_c", "ideal_temp_min_c",
                     "ideal_temp_max_c", "temp_weight", "preferred_times"}
LIMIT_FIELDS = {"max_rain_chance", "max_wind_kph", "min_feelslike_c", "max_feelslike_c"}
GOAL_FIELDS = {"duration_minutes", "sessions_per_week", "separate_days", "min_gap_minutes", "priority"}


class ParsedGoal(BaseModel):
    """One activity goal from free text; every value needs a verbatim quote."""

    activity: str = Field(max_length=64, description="e.g. run, tennis, hike, photography, or the user's own word")
    activity_quote: str
    sessions_per_week: int | None = Field(None, ge=1, le=21)
    sessions_per_week_quote: str | None = None
    duration_minutes: int | None = Field(None, ge=5, le=600)
    duration_quote: str | None = None
    priority: Literal["high", "normal", "low"] | None = None
    priority_quote: str | None = None


class ParsedGoals(BaseModel):
    goals: list[ParsedGoal] = Field(default_factory=list, max_length=8)
    clarifications_needed: list[str] = Field(default_factory=list)


GOAL_QUOTES: dict[str, str] = {"activity": "activity_quote", "sessions_per_week": "sessions_per_week_quote",
                               "duration_minutes": "duration_quote", "priority": "priority_quote"}
