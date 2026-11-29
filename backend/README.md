# Sunpocket backend

A Python FastAPI service that builds weather-aware exercise schedules. The pipeline is: forecast → candidate windows → deterministic utility ranking → CP-SAT optimization → validation → explanations. Decisions come only from those algorithms. An optional Gemini assistant and a Google Calendar connection sit on top (see below). See [ARCHITECTURE.md](../ARCHITECTURE.md), [ALGORITHMS.md](../ALGORITHMS.md) and [API_DOCUMENTATION.md](../API_DOCUMENTATION.md) at the repo root.

## Environment variables and API keys

The backend reads its settings from `backend/.env`. That file is git-ignored. `backend/.env.example` is the template you commit.

```bash
cp backend/.env.example backend/.env   # then fill in the keys
```

### Weather

The 7-day hourly forecast comes from the [Open-Meteo Forecast API](https://open-meteo.com/en/docs)
(free, no key; data CC BY 4.0, credited on the Weather screen). WeatherAPI.com is still required: it
handles location search and current conditions, and it serves the forecast when Open-Meteo is
unreachable. Its free plan returns 3 days, and the planner marks later days *tentative* instead of
inventing weather for them.

How Open-Meteo values are mapped onto the app's hourly format:
- **Preceding-hour values:** precipitation, snowfall, precipitation probability, gusts and UV
  describe the hour *before* their timestamp. They're shifted so each hour is labelled by its
  start, which means one extra day is requested so that 23:00 on day 7 is complete.
- **Units:** units are checked, and the response is rejected if any are wrong. Visibility is
  converted from metres to km.
- **Snow chance:** this is the precipitation probability when that hour is forecast as snow.
- **Missing values:** hours with missing required values are left out (`missing_hours`), and a
  window that touches a gap is never a candidate.

| Variable | Default | Purpose |
|---|---|---|
| `WEATHERAPI_KEY` | — | API key from your [weatherapi.com](https://www.weatherapi.com/) dashboard |
| `FORECAST_PROVIDER` | `open-meteo` | `open-meteo` (7 days, WeatherAPI fallback) or `weatherapi` only |
| `WEATHER_FORECAST_DAYS` | `7` | Days of hourly forecast requested from Open-Meteo (up to 15) |
| `WEATHERAPI_FORECAST_DAYS` | `3` | Days requested from WeatherAPI when it's the provider or the fallback |
| `OPEN_METEO_FORECAST_URL` | `https://api.open-meteo.com/v1/forecast` | |
| `WEATHER_CACHE_TTL_SECONDS` | `3600` | How long a stored forecast snapshot is reused before a new fetch |
| `WEATHERAPI_BASE_URL` | `https://api.weatherapi.com/v1` | |
| `WEATHER_TIMEOUT_SECONDS` | `10` | Per-request timeout |
| `WEATHER_MAX_RETRIES` | `3` | Retries on timeouts, 429 and 5xx, with exponential backoff and jitter; `Retry-After` is honoured |

The backend calls `GET /v1/search.json`, `GET /v1/forecast.json` and `GET /v1/current.json`. If the provider is down and a cached forecast exists, plans use it and say so.

### App

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | SQLite at `backend/sunpocket.db` (or an existing `backend/fieldday.db`) | Any SQLAlchemy URL, for example Postgres |
| `CORS_ORIGINS` | `http://localhost:8443,http://localhost:5173` | Frontend origins that may call the API |
| `CANDIDATE_STEP_MINUTES` | `15` | Sliding-window stride between candidate start times |
| `PLANNING_HORIZON_DAYS` | `7` | Days each plan covers. Days past the weather forecast (3 on the free WeatherAPI plan) get *provisional* runs: chosen by availability and daylight only, labelled “forecast not out yet”, and re-checked by “Check latest forecast”. |
| `OPTIMIZER_TIME_LIMIT_SECONDS` | `5` | CP-SAT time budget |

> Keys are only used server-side and are never sent to the browser. The `httpx` logger is set to WARNING because its INFO lines contain request URLs, and the WeatherAPI key is part of those URLs.

## Run

Use **Python 3.10–3.12**. OR-Tools doesn't publish builds for newer versions yet; on Python 3.15, `pip install` fails with `No matching distribution found for ortools`.

```bash
python3 --version   # check first; if it's too new, use e.g. /opt/anaconda3/bin/python3 or `conda create -n sunpocket python=3.12`
python3 -m venv backend/.venv && source backend/.venv/bin/activate
pip install -r backend/requirements.txt
python -m backend.dev                             # run from the repo root; PORT=8001 to change the port
```

`backend.dev` reloads when backend code changes and ignores `backend/.venv`. Avoid plain `uvicorn backend.main:app --reload`: it watches the whole repo, including the venv, so it restarts over and over while pip installs packages. Without auto-reload, `uvicorn backend.main:app --port 8000` works too.

Interactive API docs are at http://localhost:8000/docs. Tables are created on startup, and new columns are added to an existing database automatically (`db.ensure_schema`, additive only).

## Tests

```bash
pip install pytest
python -m pytest            # from the repo root; runs backend/tests, fully offline
```

The suite uses a throwaway SQLite database, a fake API key and synthetic forecast fixtures served through `httpx.MockTransport`; it never calls a real provider. The repo-root `forecast_test.py` is an interactive teammate script, not a test, and `pytest.ini` excludes it.

**Auth (development placeholder):** send an `X-User-Id` header with any stable string; the user is created on first request. You can also send `X-User-Timezone`. Replace `deps.current_user` with real token verification before deploying.

## Connecting the frontend

The React app calls the backend through [src/api.ts](../src/api.ts). It uses `VITE_API_URL`, which defaults to `http://localhost:8000`. To change it, copy the root `.env.example` to `.env.local` and restart Vite. CORS allows `CORS_ORIGINS`, plus any `localhost` or `127.0.0.1` port through `CORS_ORIGIN_REGEX`. If the preview runs on another host, add that origin to `CORS_ORIGINS`.

| Screen | Backend calls |
|---|---|
| Sign in / sign up | The email becomes `X-User-Id` (dev auth); `GET /api/me` |
| Today | Location search (first run), forecast, accepted plan, generate / refresh |
| Plan | Running goal (`PUT /api/goals/{id}`), commitments are blocked `availability_exceptions` |
| Review | Plan sessions, explanations, alternative times (swap), lock, feedback, accept |
| Weather | `GET /api/locations/{id}/forecast` |
| You | Locations, weather limits & preferences, planning hours (weekly rules), gap between runs |

## API by user-flow step

| Step | Endpoint |
|---|---|
| 1. Search for and select a location | `GET /api/locations/search?q=` → `POST /api/locations {weatherapi_id}` |
| 2. Set availability | `PUT /api/availability/rules` (weekly template), `POST/DELETE /api/availability/exceptions` |
| 3. Running goal | `POST /api/goals {duration_minutes, sessions_per_week, separate_days}` |
| 4. Weather limits and preferences | `PUT /api/locations/{id}/preferences {limits, preferred}` |
| 5. Generate a schedule | `POST /api/plans/generate {location_id, goal_id}` |
| 6. Review forecasts, explanations, alternatives | `GET /api/plans/{id}` (`?include_candidates=true` for every window); `GET /api/locations/{id}/forecast` |
| 7. Accept or edit | `POST /api/plans/{id}/accept`, `PATCH /api/sessions/{id} {candidate_id?, locked?}` |
| 8. Refresh weather and review changes | `POST /api/plans/{id}/refresh` returns a **proposed** new version with `changes`; accept it to apply |
| Feedback (training data) | `POST /api/feedback {candidate_id, rating 0–4, reason}` |

## System design

| Component | File | Notes |
|---|---|---|
| Weather client and cache | `services/weather.py` | Extracts only the fields the planner needs. Each fetch is stored in `forecast_snapshots`, which also serves as the cache |
| Candidate generator | `services/candidates.py` | Builds windows inside availability and daylight, with a feature snapshot for each. Windows that break a limit are kept but marked `eligible=false`, with `violations` listing why |
| Interval algebra | `services/intervals.py` | Sorted merge, multi-cut subtraction, buffers |
| Utility (Layer A ranking) | `services/utility.py` | Nonlinear deterministic utility with exact per-factor contributions |
| Ranker | `services/ranker.py` | Utility by default. When a `model_versions` row is active, a LightGBM LambdaRank model is used instead |
| Optimizer | `services/optimizer.py` | OR-Tools CP-SAT: buffers, recovery, daily limit, locked sessions, slack for unmet goals; greedy baseline; independent validator |
| Explanations | `services/explain.py` | Deterministic, from utility contributions and the binding constraints |
| Calendar export | `services/ics.py` | RFC 5545 `.ics` |
| Orchestration, refresh diff | `services/planner.py` | |
| Database | `models.py` | users, locations, preferences, availability_rules, availability_exceptions, goals, forecast_snapshots, plans, candidates, sessions, optimization_runs, feedback, model_versions |

### Offline training

```bash
python -m backend.training.train_ranker   # --min-groups 10 --k 3 --no-activate
```

On macOS, LightGBM needs the OpenMP runtime: `brew install libomp`. Without it, importing LightGBM fails; the app keeps working on the utility ranker, but training can't run.

Each plan becomes one ranking group. Labels come from explicit feedback ratings; for accepted plans, a selected session counts as 2 and an unpicked eligible window as 0. The script trains a LambdaRank model and compares its NDCG@k on held-out plans with the baseline's. It saves the model to `model_artifacts/` and records it in `model_versions`. The new model is activated only if it beats the baseline.

## Google Calendar

1. In Google Cloud console: enable the **Google Calendar API**; create an OAuth client of type **Web application**; add `http://localhost:8000/auth/google/callback` as an authorized redirect URI; while the consent screen is in *Testing*, add each user's Google account under *Test users*.
2. Put `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` and `FRONTEND_URL` (where Vite runs, e.g. `http://localhost:8443`) in `backend/.env`. Optionally set `TOKEN_ENCRYPTION_KEY`.
3. In the app: **You → Google Calendar → Connect**. The first permission is availability only (`calendar.events.freebusy`). **Allow** under "Add runs to your calendar" asks for `calendar.events.owned` as a separate step.

Busy intervals (times only, never titles or attendees) are synced with `freeBusy`, merged, stored in UTC and subtracted from your availability before preparation/travel buffers are applied. Events are created only after you confirm, with deterministic IDs so retries can't duplicate them, and Sunpocket only updates or deletes events it created. Disconnecting revokes the Google token and deletes stored tokens and busy times. Manual availability and `.ics` export keep working without a connection.

## Gemini assistant

Optional. Set `GEMINI_API_KEY` (with credits or free-tier quota) and `GEMINI_MODEL`. The assistant:

- answers through 14 function-calling tools that call the real services (forecast, preferences, availability, candidates, ranking, CP-SAT, explanations…); unimplemented capabilities (radar nowcasts, CVaR risk) answer "not available" instead of guessing;
- never changes anything itself: `propose_schedule_change` stores a proposal; the backend picks the target window from the plan's own candidates and the change is applied (and re-validated) only by `POST /api/assistant/proposals/{id}/confirm`;
- extracts preferences and feedback with structured output; every value must quote the user's words, and unsupported values are dropped;
- rewrites explanations only if every number in its text appears in the underlying facts; otherwise the deterministic explanation is returned.

Requests are rate-limited per user (`ASSISTANT_RATE_LIMIT_PER_MINUTE`), time out after `GEMINI_TIMEOUT_SECONDS`, and every model call is logged with token counts in `llm_usage` (`GET /api/assistant/usage`). If Gemini is off or failing, assistant endpoints return a clear 503 and the rest of the app is unaffected.

## Accounts, migrations, background jobs

- **Authentication**:
  - `AUTH_MODE=dev` (default) keeps the `X-User-Id` header for local development.
  - `AUTH_MODE=token` turns on email + password accounts (scrypt) with signed session tokens.
    Set `SECRET_KEY` to a long random string. "Sign out on all devices" is under You → Privacy.
- **Migrations**: `python -m backend.migrate` applies Alembic migrations. The baseline revision
  adopts any existing database without data loss. New schema changes go in
  `backend/migrations/versions/`.
- **Token encryption**: `TOKEN_ENCRYPTION_KEY` may list several comma-separated keys (newest
  first) to rotate keys.
- **Background jobs**: `BACKGROUND_JOBS_ENABLED=true` re-checks accepted plans against new
  forecasts and re-syncs Google Calendar every `CALENDAR_SYNC_INTERVAL_SECONDS`. Both only ever
  *propose* changes.

## Google Calendar event import

Plan tab → **Import calendar** asks Google for read-only access to event details
(`calendar.events.readonly` and `calendar.calendarlist.readonly`), in addition to freeBusy.
Events become commitments. Free, declined and working-location events don't block, and you can
mark any event "Ignore". Sunpocket never changes your Google events, and titles are never sent to
Gemini. While your OAuth consent screen is in *Testing*, add each Google account as a test user.

## Radar, ensemble and personalization settings

All optional with working defaults (see `.env.example`):
- Radar: `RADAR_PROVIDER` (mrms | none), `MRMS_BASE_URL` (either `…/2D` or `…/data/` works),
  `MRMS_PRODUCT`, `RADAR_HISTORY_MINUTES`, `NOWCAST_HORIZON_MINUTES`. MRMS covers the contiguous
  US only; elsewhere the radar screen says so. With fast-moving rain, STEPS members lose coverage
  at the domain edge within an hour; raise `RADAR_DOMAIN_KM` (default 120) for longer leads. First radar load downloads ~4 MB and takes ~10 s.
- Ensemble: `ENSEMBLE_FORECAST_ENABLED`, `ENSEMBLE_MODEL=gfs025`, `CVAR_ALPHA`, `RISK_AVERSION`.
- Learning: `RANKING_MODEL`, `BANDIT_EXPLORATION`, `BANDIT_SAFE_MARGIN`.
- Replanning: `REPLAN_IMPROVEMENT_THRESHOLD`, `BACKGROUND_JOBS_ENABLED` (off by default).
- Monitoring: `ADMIN_TOKEN` enables `GET /api/metrics`.

Optional research extras: `pip install -r backend/requirements-research.txt` (pySTEPS needs
`brew install libomp` on macOS, or install it from conda-forge).

## NWS alerts

Set `NWS_USER_AGENT` (e.g. `Sunpocket (you@example.com)`) to enable `api.weather.gov` active alerts for US locations. They are informational in this phase; they don't yet act as a scheduling constraint.
