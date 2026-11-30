"""Database tables (one class per table in the database design)."""

import datetime as dt
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(dt: datetime) -> datetime:
    """SQLite drops tzinfo; every stored datetime is UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    auth_subject: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255))
    display_name: Mapped[str | None] = mapped_column(String(120))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    password_hash: Mapped[str | None] = mapped_column(String(255))  # scrypt; None for dev-header users
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # bump = sign out everywhere
    # Google's stable account identifier (ID token `sub`) once the user signs in with Google.
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True, index=True)


class Location(Base):
    __tablename__ = "locations"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    region: Mapped[str | None] = mapped_column(String(255))
    country: Mapped[str | None] = mapped_column(String(255))
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    timezone: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32), default="weatherapi")
    provider_ref: Mapped[str] = mapped_column(String(64))  # query string, e.g. "id:2801268"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Preference(Base):
    __tablename__ = "preferences"
    __table_args__ = (UniqueConstraint("user_id", "location_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"))
    limits: Mapped[dict[str, Any]] = mapped_column(JSON)  # hard limits -> WeatherLimits
    preferred: Mapped[dict[str, Any]] = mapped_column(JSON)  # soft -> PreferredConditions
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class AvailabilityRule(Base):
    __tablename__ = "availability_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    weekday: Mapped[int] = mapped_column(Integer)  # 0 = Monday … 6 = Sunday
    start_local: Mapped[str] = mapped_column(String(5))  # "HH:MM"
    end_local: Mapped[str] = mapped_column(String(5))


class AvailabilityException(Base):
    __tablename__ = "availability_exceptions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    date: Mapped[dt.date] = mapped_column(Date, index=True)
    start_local: Mapped[str] = mapped_column(String(5))
    end_local: Mapped[str] = mapped_column(String(5))
    kind: Mapped[str] = mapped_column(String(16))  # "available" | "blocked"
    note: Mapped[str | None] = mapped_column(String(255))
    # Commitments imported from Google Calendar share this table (one canonical source).
    # For those, start/end epochs are authoritative; date/start_local/end_local are for display
    # (in the user's timezone, clipped to the start day).
    source: Mapped[str] = mapped_column(String(16), default="manual", server_default="manual")  # manual | google | google_busy
    external_id: Mapped[str | None] = mapped_column(String(255), index=True)  # calendar id + event id (+ instance)
    calendar_id: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(Text)  # never sent to the LLM
    start_epoch: Mapped[int | None] = mapped_column(Integer, index=True)
    end_epoch: Mapped[int | None] = mapped_column(Integer)
    all_day: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    blocking: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")  # busy (opaque, not declined)
    excluded: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")  # user: ignore for scheduling
    status_detail: Mapped[str | None] = mapped_column(String(64))  # why non-blocking (free, declined, …)
    recurring_event_id: Mapped[str | None] = mapped_column(String(255))
    remote_updated: Mapped[str | None] = mapped_column(String(64))  # Google `updated` timestamp
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Goal(Base):
    __tablename__ = "goals"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    activity: Mapped[str] = mapped_column(String(64), default="run")
    duration_minutes: Mapped[int] = mapped_column(Integer)
    sessions_per_week: Mapped[int] = mapped_column(Integer)
    separate_days: Mapped[bool] = mapped_column(Boolean, default=True)
    min_gap_minutes: Mapped[int] = mapped_column(Integer, default=0)
    prep_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    travel_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_sessions_per_day: Mapped[int | None] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Multi-activity (all optional; old goals keep working)
    label: Mapped[str | None] = mapped_column(String(64))  # display name, e.g. "Sunset photos"
    location_id: Mapped[int | None] = mapped_column(Integer)  # None → the user's current location
    priority: Mapped[int] = mapped_column(Integer, default=2, server_default="2")  # 1 low · 2 normal · 3 high
    limits_override: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # per-activity hard limits
    preferred_override: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # per-activity soft preferences
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ForecastSnapshot(Base):
    __tablename__ = "forecast_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), default="weatherapi")
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"), index=True)
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    forecast_days: Mapped[int] = mapped_column(Integer)
    values: Mapped[dict[str, Any]] = mapped_column(JSON)  # normalized, see services/weather.py


class ModelVersion(Base):
    __tablename__ = "model_versions"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))  # "baseline" | "lgbm-lambdarank"
    artifact_uri: Mapped[str | None] = mapped_column(String(512))
    feature_schema: Mapped[list[str]] = mapped_column(JSON)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"))
    goal_id: Mapped[int] = mapped_column(ForeignKey("goals.id"))
    range_start: Mapped[dt.date] = mapped_column(Date)
    range_end: Mapped[dt.date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), default="draft")
    # draft -> accepted -> superseded; refresh creates a "proposed" child plan
    version: Mapped[int] = mapped_column(Integer, default=1)
    parent_plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id"))
    model_version_id: Mapped[int | None] = mapped_column(ForeignKey("model_versions.id"))
    ranker_name: Mapped[str] = mapped_column(String(64), default="baseline")
    forecast_snapshot_id: Mapped[int] = mapped_column(ForeignKey("forecast_snapshots.id"))
    ensemble_snapshot_id: Mapped[int | None] = mapped_column(Integer)
    goal_ids: Mapped[list[int] | None] = mapped_column(JSON)  # all goals in a joint plan (None → [goal_id])
    profile: Mapped[str | None] = mapped_column(String(24))  # balanced | weather_first | …
    notes: Mapped[str | None] = mapped_column(Text)
    changes: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)  # diff vs parent
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    location: Mapped[Location] = relationship()
    goal: Mapped[Goal] = relationship()
    snapshot: Mapped[ForecastSnapshot] = relationship()
    candidates: Mapped[list["Candidate"]] = relationship(
        back_populates="plan", cascade="all, delete-orphan", order_by="Candidate.start_epoch"
    )
    sessions: Mapped[list["PlannedSession"]] = relationship(
        back_populates="plan", cascade="all, delete-orphan"
    )
    optimization_runs: Mapped[list["OptimizationRun"]] = relationship(cascade="all, delete-orphan")


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    start_epoch: Mapped[int] = mapped_column(Integer)
    end_epoch: Mapped[int] = mapped_column(Integer)
    features: Mapped[dict[str, float]] = mapped_column(JSON)  # feature snapshot for the ranker
    display: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # condition text/icon
    eligible: Mapped[bool] = mapped_column(Boolean)
    violations: Mapped[list[str]] = mapped_column(JSON, default=list)
    score: Mapped[float | None] = mapped_column(Float)  # normalized 0..1 within the plan
    rank: Mapped[int | None] = mapped_column(Integer)
    goal_id: Mapped[int | None] = mapped_column(Integer, index=True)  # which goal's window (None → plan.goal_id)

    plan: Mapped[Plan] = relationship(back_populates="candidates")


class PlannedSession(Base):
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    candidate_id: Mapped[int] = mapped_column(ForeignKey("candidates.id"))
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    explanation: Mapped[str | None] = mapped_column(Text)
    alternative_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    outcome: Mapped[str | None] = mapped_column(String(24))  # completed | weather_cancelled | … (latest)

    goal_id: Mapped[int | None] = mapped_column(Integer)  # multi-activity plans; None → plan.goal_id

    plan: Mapped[Plan] = relationship(back_populates="sessions")
    candidate: Mapped[Candidate] = relationship()


class OptimizationRun(Base):
    """One solver call: what was asked, what came back, and the greedy baseline for comparison."""

    __tablename__ = "optimization_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    solver: Mapped[str] = mapped_column(String(32))  # "cp-sat"
    status: Mapped[str] = mapped_column(String(32))  # OPTIMAL | FEASIBLE | INFEASIBLE | …
    objective: Mapped[float | None] = mapped_column(Float)
    best_bound: Mapped[float | None] = mapped_column(Float)
    runtime_ms: Mapped[float] = mapped_column(Float)
    selected: Mapped[int] = mapped_column(Integer)
    target: Mapped[int] = mapped_column(Integer)
    shortfall: Mapped[int] = mapped_column(Integer)
    greedy_objective: Mapped[float | None] = mapped_column(Float)
    greedy_selected: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # reasons, params
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Feedback(Base):
    __tablename__ = "feedback"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    candidate_id: Mapped[int] = mapped_column(ForeignKey("candidates.id"), index=True)
    rating: Mapped[int] = mapped_column(Integer)  # 0 (bad) … 4 (great)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ── Google Calendar ────────────────────────────────────────────────────────


class CalendarConnection(Base):
    """One Google connection per user. Tokens are Fernet-encrypted at rest."""

    __tablename__ = "calendar_connections"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(16), default="google")
    scopes: Mapped[list[str]] = mapped_column(JSON, default=list)  # granted scopes
    access_token_enc: Mapped[str] = mapped_column(Text)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[int | None] = mapped_column(Integer)  # epoch seconds
    selected_calendars: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["primary"])
    status: Mapped[str] = mapped_column(String(24), default="connected")  # | reauth_required
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    last_import_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # last *successful* event import
    import_summary: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class OAuthState(Base):
    """Pending authorization request: single use, expires after 10 minutes."""

    __tablename__ = "oauth_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)  # sha256(state)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    code_verifier_enc: Mapped[str] = mapped_column(Text)  # PKCE verifier, encrypted
    scopes: Mapped[list[str]] = mapped_column(JSON)
    expires_at: Mapped[int] = mapped_column(Integer)
    used: Mapped[bool] = mapped_column(Boolean, default=False)


class GoogleSignInFlow(Base):
    """One "Sign in with Google" attempt (OpenID Connect). Separate from Calendar authorization.

    Secrets are stored only as SHA-256 hashes (state, browser cookie, tab key, result code) or
    encrypted (PKCE verifier). The flow is single use and expires after 10 minutes; the one-time
    result code the browser trades for a session expires after 2 minutes.
    """

    __tablename__ = "google_signin_flows"

    id: Mapped[int] = mapped_column(primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    browser_hash: Mapped[str] = mapped_column(String(64))  # sha256 of the HttpOnly cookie set at start
    client_hash: Mapped[str] = mapped_column(String(64))  # sha256 of the tab's sessionStorage key
    nonce: Mapped[str] = mapped_column(String(64))  # must come back inside the ID token
    code_verifier_enc: Mapped[str] = mapped_column(Text)  # PKCE verifier, encrypted
    timezone: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[int] = mapped_column(Integer)
    callback_used: Mapped[bool] = mapped_column(Boolean, default=False)
    # Filled in by the callback:
    result: Mapped[str | None] = mapped_column(String(16))  # "login" | "link"
    result_code_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    result_expires_at: Mapped[int | None] = mapped_column(Integer)
    result_used: Mapped[bool] = mapped_column(Boolean, default=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    google_sub: Mapped[str | None] = mapped_column(String(255))
    google_email: Mapped[str | None] = mapped_column(String(255))
    google_name: Mapped[str | None] = mapped_column(String(120))


class CalendarBusyInterval(Base):
    """Busy time from freeBusy, UTC epochs. No titles or attendees are ever stored."""

    __tablename__ = "calendar_busy_intervals"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    start_epoch: Mapped[int] = mapped_column(Integer)
    end_epoch: Mapped[int] = mapped_column(Integer)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CalendarEvent(Base):
    """An event this app created. Only these are ever updated or deleted."""

    __tablename__ = "calendar_events"
    __table_args__ = (UniqueConstraint("user_id", "session_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    session_id: Mapped[int] = mapped_column(Integer)
    plan_id: Mapped[int] = mapped_column(Integer)
    google_event_id: Mapped[str] = mapped_column(String(128), unique=True)
    calendar_id: Mapped[str] = mapped_column(String(255), default="primary")
    start_epoch: Mapped[int] = mapped_column(Integer)
    end_epoch: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="active")  # | deleted
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ── Assistant ──────────────────────────────────────────────────────────────


class LlmUsage(Base):
    __tablename__ = "llm_usage"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(32))  # chat | parse-preferences | …
    model: Mapped[str] = mapped_column(String(64))
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0)
    status: Mapped[str] = mapped_column(String(16))  # ok | error
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AssistantProposal(Base):
    """A change the assistant (or API) proposes. Nothing changes until the user confirms."""

    __tablename__ = "assistant_proposals"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    summary: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # applied | rejected | expired | failed
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    source: Mapped[str] = mapped_column(String(16), default="assistant")
    expires_at: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FeedbackObservation(Base):
    """Structured feedback extracted from free text: a *proposed* observation until confirmed."""

    __tablename__ = "feedback_observations"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    session_id: Mapped[int | None] = mapped_column(Integer)
    candidate_id: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(24))
    text: Mapped[str] = mapped_column(Text)
    structured: Mapped[dict[str, Any]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="proposed")  # confirmed | rejected
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ── Personalization (Phase 4) ──────────────────────────────────────────────


class RecommendationImpression(Base):
    """A window the API served for display: a planned session or one of its alternatives.

    One plan is one recommendation request (query group). Windows never served are absent here,
    so they are never treated as rejected.
    """

    __tablename__ = "recommendation_impressions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    plan_id: Mapped[int] = mapped_column(Integer, index=True)
    candidate_id: Mapped[int] = mapped_column(Integer, index=True)
    role: Mapped[str] = mapped_column(String(16))  # session | alternative
    position: Mapped[int] = mapped_column(Integer)  # order within the role
    rank: Mapped[int | None] = mapped_column(Integer)  # ranker position among eligible windows
    policy: Mapped[str] = mapped_column(String(48))  # ranker name
    mean_utility: Mapped[float | None] = mapped_column(Float)
    sd_utility: Mapped[float | None] = mapped_column(Float)
    sampled_utility: Mapped[float | None] = mapped_column(Float)
    explored: Mapped[bool] = mapped_column(Boolean, default=False)
    seed: Mapped[int | None] = mapped_column(Integer)
    exploration: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InteractionEvent(Base):
    """A raw outcome, stored before (and independently of) any reward computed from it."""

    __tablename__ = "interaction_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(24))  # see services/preferences.INTERACTION_KINDS
    activity: Mapped[str] = mapped_column(String(32), default="run")
    plan_id: Mapped[int | None] = mapped_column(Integer)
    session_id: Mapped[int | None] = mapped_column(Integer)
    candidate_id: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    source: Mapped[str] = mapped_column(String(16), default="user")  # user | assistant
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RewardEvent(Base):
    """Reward derived from one interaction event by a versioned reward function."""

    __tablename__ = "reward_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    interaction_id: Mapped[int] = mapped_column(ForeignKey("interaction_events.id"), index=True)
    activity: Mapped[str] = mapped_column(String(32))
    candidate_id: Mapped[int] = mapped_column(Integer, index=True)
    reward: Mapped[float] = mapped_column(Float)
    reward_function: Mapped[str] = mapped_column(String(16))
    phi: Mapped[list[float]] = mapped_column(JSON)  # preference features at recommendation time
    feature_schema: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class PreferenceComparison(Base):
    """A pairwise question (calibration) or a revealed preference (the user moved a run)."""

    __tablename__ = "preference_comparisons"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    activity: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16))  # calibration | session_move
    location_id: Mapped[int | None] = mapped_column(Integer)
    start_a: Mapped[int] = mapped_column(Integer)
    start_b: Mapped[int] = mapped_column(Integer)
    phi_a: Mapped[list[float]] = mapped_column(JSON)
    phi_b: Mapped[list[float]] = mapped_column(JSON)
    display_a: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    display_b: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    feature_schema: Mapped[int] = mapped_column(Integer)
    selection: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)  # EIG, predicted p, focus
    choice: Mapped[str | None] = mapped_column(String(8))  # a | b | skip; None = not answered
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PreferencePosterior(Base):
    """Snapshot of a user's posterior after each update (history; the latest row is current)."""

    __tablename__ = "preference_posteriors"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    activity: Mapped[str] = mapped_column(String(32))
    feature_names: Mapped[list[str]] = mapped_column(JSON)
    feature_schema: Mapped[int] = mapped_column(Integer)
    prior_mean: Mapped[list[float]] = mapped_column(JSON)
    prior_sd: Mapped[float] = mapped_column(Float)
    mean: Mapped[list[float]] = mapped_column(JSON)
    cov: Mapped[list[list[float]]] = mapped_column(JSON)
    n_comparisons: Mapped[int] = mapped_column(Integer)
    n_rewards: Mapped[int] = mapped_column(Integer)
    iterations: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ── Probabilistic optimization and replanning (Phase 3) ───────────────────


class EnsembleSnapshot(Base):
    """Ensemble forecast metadata; the member arrays live in a JSON file under data/ensembles/."""

    __tablename__ = "ensemble_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32), default="open-meteo")
    model: Mapped[str] = mapped_column(String(32))
    members: Mapped[int] = mapped_column(Integer)
    hours: Mapped[int] = mapped_column(Integer)
    first_epoch: Mapped[int] = mapped_column(Integer)
    last_epoch: Mapped[int] = mapped_column(Integer)
    path: Mapped[str] = mapped_column(String(512))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RiskEvaluation(Base):
    __tablename__ = "risk_evaluations"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(Integer, index=True)
    method: Mapped[str] = mapped_column(String(32))  # ensemble-cvar | unavailable
    ensemble_snapshot_id: Mapped[int | None] = mapped_column(Integer)
    goal_ids: Mapped[list[int] | None] = mapped_column(JSON)  # all goals in a joint plan (None → [goal_id])
    alpha: Mapped[float] = mapped_column(Float)
    members: Mapped[int] = mapped_column(Integer, default=0)
    expected_shortfall: Mapped[float | None] = mapped_column(Float)
    cvar: Mapped[float | None] = mapped_column(Float)
    p_goal_met: Mapped[float | None] = mapped_column(Float)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ReplanningEvent(Base):
    __tablename__ = "replanning_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    plan_id: Mapped[int] = mapped_column(Integer, index=True)
    plan_version: Mapped[int] = mapped_column(Integer)
    trigger: Mapped[str] = mapped_column(String(32))  # manual | forecast | radar | calendar | schedule | preferences
    idempotency_key: Mapped[str | None] = mapped_column(String(64), index=True)
    improvement: Mapped[float | None] = mapped_column(Float)
    threshold: Mapped[float] = mapped_column(Float)
    safety_violations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    proposed_plan_id: Mapped[int | None] = mapped_column(Integer)
    decision: Mapped[str] = mapped_column(String(24))  # proposed | not_worth_it | conflict
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ── Radar (Phase 2) ────────────────────────────────────────────────────────


class RadarFrame(Base):
    """One observed radar frame cropped + reprojected around a location; array in data/radar/."""

    __tablename__ = "radar_frames"
    __table_args__ = (UniqueConstraint("location_id", "product", "valid_epoch"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))  # mrms | fixture
    product: Mapped[str] = mapped_column(String(32))
    valid_epoch: Mapped[int] = mapped_column(Integer, index=True)
    source_file: Mapped[str] = mapped_column(String(255))
    path: Mapped[str] = mapped_column(String(512))
    resolution_m: Mapped[float] = mapped_column(Float)
    shape: Mapped[list[int]] = mapped_column(JSON)
    coverage: Mapped[float] = mapped_column(Float)  # fraction of cells with valid data
    max_mmh: Mapped[float | None] = mapped_column(Float)
    point_mmh: Mapped[float | None] = mapped_column(Float)  # at the location; None = no coverage
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NowcastRun(Base):
    __tablename__ = "nowcast_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("locations.id"), index=True)
    method: Mapped[str] = mapped_column(String(32))  # persistence | optical_flow | steps
    init_epoch: Mapped[int] = mapped_column(Integer)  # latest observation used
    horizon_minutes: Mapped[int] = mapped_column(Integer)
    step_minutes: Mapped[int] = mapped_column(Integer)
    members: Mapped[int] = mapped_column(Integer, default=1)
    path: Mapped[str | None] = mapped_column(String(512))  # predicted grids (.npz)
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
