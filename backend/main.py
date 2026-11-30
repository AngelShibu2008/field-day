"""Sunpocket backend. Run from the repo root:  uvicorn backend.main:app --reload --port 8000"""

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .config import get_settings
from .db import init_db
from .routes import assistant, auth, calendar, monitoring, plans, preferences, radar, setup, timeline
from .services.assistant.llm import AssistantUnavailable
from .services.assistant.proposals import ProposalError
from .services.google_calendar import CalendarError
from .services.optimizer import LockConflictError, OptimizerInputError
from .services.weather import WeatherError

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include the API key in the URL
settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    problems = settings.production_problems()
    if problems:
        raise RuntimeError("Refusing to start in production: " + "; ".join(problems))
    for note in settings.setup_notes():
        logging.getLogger("sunpocket").warning(note)
    init_db()
    settings.model_dir.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    if settings.background_jobs_enabled:  # opt-in: periodic forecast refresh → replanning *proposals*
        from .services.replan import start_worker

        start_worker(stop)
    yield
    stop.set()


app = FastAPI(title="Sunpocket API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_origin_regex=settings.cors_origin_regex or None,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(WeatherError)
@app.exception_handler(CalendarError)
@app.exception_handler(AssistantUnavailable)
@app.exception_handler(ProposalError)
def service_error(_: Request, exc: Exception):
    return JSONResponse(status_code=getattr(exc, "status_code", 502), content={"detail": str(exc)})


@app.exception_handler(LockConflictError)
def lock_conflict(_: Request, exc: LockConflictError):
    """Locked sessions can't all be kept. Nothing was dropped; the user decides (or repairs)."""
    return JSONResponse(status_code=409, content={
        "detail": "Some of your locked runs can't all happen under your goal's rules. Unlock or move one, "
                  "or retry with repair_locks=true to keep as many locks as possible.",
        "code": "lock_conflict", "conflicts": exc.conflicts})


@app.exception_handler(OptimizerInputError)
def optimizer_input(_: Request, exc: OptimizerInputError):
    return JSONResponse(status_code=422, content={"detail": f"Invalid scheduling input: {exc}", "code": "invalid_input"})


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "weather_configured": bool(settings.weatherapi_key),
        "assistant_available": settings.gemini_active,  # Gemini is an optional language layer
        "google_calendar_configured": settings.google_configured,
        "nws_alerts_configured": bool(settings.nws_user_agent.strip()),
        "planning_horizon_days": settings.planning_horizon_days,
        "auth_mode": settings.auth_mode,
        "database": "sqlite" if settings.database_url.strip().startswith("sqlite") else "postgres",
        "database_persistent": not settings.database_is_ephemeral,
        "forecast_days": settings.weather_forecast_days,
    }


app.include_router(auth.router)
app.include_router(auth.login_router)
app.include_router(setup.router)
app.include_router(plans.router)
app.include_router(preferences.router)
app.include_router(radar.router)
app.include_router(monitoring.router)
app.include_router(timeline.router)
app.include_router(assistant.router)
app.include_router(calendar.router)
app.include_router(calendar.callback_router)
