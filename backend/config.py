"""Settings loaded from environment variables and backend/.env."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent


def _default_sqlite():
    """backend/sunpocket.db, or the pre-rename backend/fieldday.db if that's where local data is."""
    legacy = BACKEND_DIR / "fieldday.db"
    current = BACKEND_DIR / "sunpocket.db"
    return legacy if legacy.exists() and not current.exists() else current


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore"
    )

    # Weather: WeatherAPI.com
    weatherapi_key: str = ""
    weatherapi_base_url: str = "https://api.weatherapi.com/v1"
    # Forecast provider: "open-meteo" (7-day hourly, free, no key) with WeatherAPI as fallback,
    # or "weatherapi" only. WeatherAPI always serves location search and current conditions.
    forecast_provider: Literal["open-meteo", "weatherapi"] = "open-meteo"
    open_meteo_forecast_url: str = "https://api.open-meteo.com/v1/forecast"
    weather_forecast_days: int = Field(7, ge=1, le=15)  # days requested from the primary provider
    weatherapi_forecast_days: int = Field(3, ge=1, le=14)  # free plan: 3
    weather_cache_ttl_seconds: int = Field(3600, ge=0)
    weather_timeout_seconds: float = 10.0
    weather_max_retries: int = Field(3, ge=0, le=8)  # retries on timeouts, 429 and 5xx

    # Gemini: natural-language interface only. It never makes scheduling decisions; every
    # number it reports comes from a backend tool. The app works fully without it.
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"  # verified with models.list on 2026-11-24
    gemini_enabled: bool = True  # also requires a key
    gemini_timeout_seconds: float = 30.0
    assistant_rate_limit_per_minute: int = Field(10, ge=1)
    assistant_max_tool_rounds: int = Field(6, ge=1, le=12)

    # Google Calendar (OAuth 2.0 web-server flow)
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/auth/google/callback"
    frontend_url: str = "http://localhost:8443"  # where the OAuth callback sends the browser back
    # Sign in with Google (OpenID Connect) uses the same OAuth client but its own callback. Empty →
    # derived from GOOGLE_REDIRECT_URI: https://<api domain>/auth/google/login/callback
    google_login_redirect_uri: str = ""
    google_signin_enabled: bool = True  # also requires GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
    # Fernet key for OAuth tokens at rest. Empty → a development key is generated in
    # backend/.token_key (git-ignored). Set it explicitly in production.
    token_encryption_key: str = ""

    # NOAA NWS alerts: api.weather.gov requires an identifying User-Agent (app + contact).
    nws_user_agent: str = ""

    # App
    database_url: str = f"sqlite:///{_default_sqlite()}"
    cors_origins: str = "http://localhost:8443,http://localhost:5173"
    cors_origin_regex: str = r"https?://(localhost|127\.0\.0\.1)(:\d+)?"  # any local dev port
    candidate_step_minutes: int = Field(  # sliding-window stride
        15, ge=5, validation_alias=AliasChoices("candidate_step_minutes", "candidate_interval_minutes")
    )
    planning_horizon_days: int = Field(7, ge=1, le=14)  # days to plan; beyond the forecast = provisional
    optimizer_time_limit_seconds: float = Field(
        5.0, gt=0, validation_alias=AliasChoices("optimizer_time_limit_seconds", "optimization_timeout_seconds")
    )
    model_dir: Path = BACKEND_DIR / "model_artifacts"
    data_dir: Path = BACKEND_DIR / "data"  # ensemble arrays, radar frames (git-ignored)

    # Personalization (Phase 4). RANKING_MODEL: "bayesian_pairwise" (learned once the user has
    # feedback; the manual utility until then) or "utility" (never learn). Other values act as
    # "bayesian_pairwise"; an active offline LightGBM model always takes precedence.
    ranking_model: str = "bayesian_pairwise"
    online_learning_enabled: bool = True  # record feedback into the posterior
    personalization_min_observations: int = Field(1, ge=0)  # feedback needed before the learned ranker is used
    # Thompson sampling scale on the posterior sd. Default 0 (off): the seeded simulation did not show
    # an improvement over greedy posterior-mean ranking (EVALUATION.md). Set > 0 to experiment.
    bandit_exploration: float = Field(0.0, ge=0, le=3)
    bandit_safe_margin: float = Field(0.15, ge=0, le=1)  # explore only windows within this utility of the best
    bandit_seed: int | None = None  # fixed seed for reproducible sampling (tests, simulations)
    calibration_max_comparisons: int = Field(12, ge=1, le=50)

    # Probabilistic optimization (Phase 3): Open-Meteo ensemble members as weather scenarios.
    ensemble_forecast_enabled: bool = True
    ensemble_api_url: str = "https://ensemble-api.open-meteo.com/v1/ensemble"
    ensemble_model: str = "gfs025"  # 31 members (control + 30), verified against the live API
    ensemble_cache_ttl_seconds: int = 3 * 3600
    ensemble_timeout_seconds: float = 15.0
    cvar_alpha: float = Field(0.9, ge=0.5, lt=1.0)
    risk_aversion: float = Field(0.5, ge=0, le=5)  # λ on CVaR of weather shortfall (sessions)
    wet_precip_mm_per_hour: float = Field(0.3, ge=0)  # a member hour above this washes a session out
    stability_weight: float = Field(0.3, ge=0, le=2)  # utility bonus for keeping an accepted session
    stability_tau_hours: float = Field(24.0, gt=0)  # near-term sessions get the larger bonus
    replan_improvement_threshold: float = Field(0.05, ge=0)  # utility units; below this no new plan is proposed
    replan_interval_seconds: int = Field(3600, ge=60)  # background check for distant sessions
    background_jobs_enabled: bool = False  # periodic forecast refresh + replanning proposals + calendar sync
    calendar_sync_interval_seconds: int = Field(1800, ge=300)  # background Google Calendar re-sync

    # Radar (Phase 2): NOAA MRMS PrecipRate (verified 2026-11-24: 2-minute files under /2D/PrecipRate/,
    # GRIB2 + gzip, 0.01° CONUS grid, mm/h, −1 missing, −3 no coverage).
    radar_enabled: bool = True
    radar_provider: str = "mrms"  # mrms | none
    mrms_base_url: str = "https://mrms.ncep.noaa.gov/2D"  # ".../data/" also works (normalized)
    radar_product: str = Field("PrecipRate", validation_alias=AliasChoices("radar_product", "mrms_product"))
    radar_history_minutes: int | None = None  # if set, frames = history / interval + 1
    radar_domain_km: float = Field(120.0, ge=20, le=400)  # square crop around the location
    radar_resolution_km: float = Field(1.0, ge=0.5, le=5)  # metric grid spacing after reprojection
    radar_frames: int = Field(6, ge=2, le=24)  # observed frames kept in the buffer
    radar_frame_interval_minutes: int = Field(10, ge=2, le=30)
    radar_max_age_minutes: int = Field(30, ge=5)  # older latest frame → radar treated as unavailable
    nowcast_horizon_minutes: int = Field(90, ge=10, le=180)
    nowcast_step_minutes: int = Field(5, ge=2, le=15)
    rain_threshold_mm_per_hour: float = Field(0.5, ge=0)
    nowcast_ensemble_members: int = Field(20, ge=2, le=50)
    radar_timeout_seconds: float = 20.0

    # Authentication. "dev": the X-User-Id header identifies the user (local development only).
    # "token": email + password accounts; requests need `Authorization: Bearer <token>`.
    auth_mode: str = "dev"
    environment: str = "development"  # "production" enables the startup safety checks (also on Railway)
    allow_insecure_dev_auth: bool = False  # escape hatch for private demos only
    secret_key: str = ""  # signs session tokens; empty → a generated dev key in backend/.session_key
    session_ttl_hours: int = Field(720, ge=1, le=8760)

    # Monitoring: /api/metrics needs X-Admin-Token equal to this; empty = monitoring disabled.
    admin_token: str = ""  # periodic forecast refresh + replanning proposals

    @property
    def mrms_root(self) -> str:
        """Base URL of the 2D product directories, whatever form MRMS_BASE_URL takes."""
        base = (self.mrms_base_url or "https://mrms.ncep.noaa.gov/2D").rstrip("/")
        return base if base.endswith("/2D") else base + "/2D"

    @property
    def radar_frame_count(self) -> int:
        if self.radar_history_minutes:
            return max(2, min(24, self.radar_history_minutes // self.radar_frame_interval_minutes + 1))
        return self.radar_frames

    @property
    def gemini_active(self) -> bool:
        return self.gemini_enabled and bool(self.gemini_api_key.strip())

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id.strip() and self.google_client_secret.strip())

    @property
    def google_signin_configured(self) -> bool:
        return self.google_signin_enabled and self.google_configured

    @property
    def google_login_callback(self) -> str:
        explicit = self.google_login_redirect_uri.strip()
        if explicit:
            return explicit
        from urllib.parse import urlsplit

        parts = urlsplit(self.google_redirect_uri.strip())
        return f"{parts.scheme}://{parts.netloc}/auth/google/login/callback"

    @property
    def cors_origin_list(self) -> list[str]:
        origins = [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]
        front = self.frontend_url.strip().rstrip("/")
        if front and front not in origins:
            origins.append(front)  # the deployed frontend is always allowed
        return origins

    @property
    def is_production(self) -> bool:
        """ENVIRONMENT=production, or running on Railway (it sets RAILWAY_ENVIRONMENT_NAME)."""
        import os

        return self.environment.lower() == "production" or bool(os.environ.get("RAILWAY_ENVIRONMENT_NAME"))

    def setup_notes(self) -> list[str]:
        """Optional features that are off or misconfigured; logged at startup (not fatal)."""
        notes = []
        if not self.google_configured:
            notes.append("Google Calendar is off: set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET "
                         "(on Railway: the api service's Variables; backend/.env is not in the image).")
        elif self.is_production and "localhost" in self.google_redirect_uri:
            notes.append("GOOGLE_REDIRECT_URI still points to localhost; set it to "
                         "https://<api domain>/auth/google/callback and add that URI in Google Cloud Console.")
        if self.google_signin_configured and self.is_production and not self.google_login_callback.startswith("https://"):
            notes.append(f"Sign in with Google needs an https callback in production (now {self.google_login_callback}); "
                         "set GOOGLE_REDIRECT_URI or GOOGLE_LOGIN_REDIRECT_URI to your https API domain.")
        if not self.weatherapi_key:
            notes.append("WEATHERAPI_KEY is not set: forecasts and planning won't work.")
        return notes

    def production_problems(self) -> list[str]:
        """Settings that are unsafe on a public server. The app refuses to start with any of them."""
        if not self.is_production or self.allow_insecure_dev_auth:
            return []
        problems = []
        if self.auth_mode != "token":
            problems.append("AUTH_MODE must be 'token' (the dev X-User-Id header lets anyone act as any user)")
        if len(self.secret_key.strip()) < 32:
            problems.append("SECRET_KEY must be set to a random string of at least 32 characters")
        if not self.token_encryption_key.strip():
            problems.append("TOKEN_ENCRYPTION_KEY must be set (a generated key file would be lost on redeploy)")
        if self.database_is_ephemeral:
            problems.append("DATABASE_URL must point to a persistent database such as Railway Postgres "
                            "(${{Postgres.DATABASE_URL}}); a SQLite file inside the container is erased on every redeploy")
        return problems

    @property
    def database_is_ephemeral(self) -> bool:
        """SQLite outside a mounted volume: accounts and plans would vanish when the container is replaced."""
        url = self.database_url.strip()
        if not url.startswith("sqlite"):
            return False
        volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
        path = url.split("///", 1)[-1]
        return not (volume and Path(path).resolve().is_relative_to(Path(volume).resolve()))


@lru_cache
def get_settings() -> Settings:
    return Settings()
