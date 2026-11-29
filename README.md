# Sunpocket

We are building an intelligent calendar/planner that suggests how to schedule or reschedule outdoor events based on user preferences and real-time weather conditions. Our product helps outdoor enthusiasts, daily commuters, athletes, gardeners, and event planners organize their days with precision.

## What works today

- **Several activities at once**: running, walking, cycling, hiking, tennis, outdoor workouts, photography or anything you type. Each has its own frequency, duration, recovery, priority, location and weather limits, and all are planned together with no double-booking.
- **Your calendar**: import Google Calendar events (read-only, with titles) as commitments, Sync Now from the Plan tab, ignore individual events, add manual commitments. Imported changes trigger conflict checks and a proposed new plan.
- **Weather**: WeatherAPI forecasts, the Open-Meteo GFS ensemble (31 members) for uncertainty, live NOAA MRMS radar with persistence, optical-flow and pySTEPS ensemble nowcasts, and NWS alerts.
- **Ranking**: transparent utility, then activity-specific Bayesian preferences learned from quick A/B questions and outcomes. Thompson sampling exploration is available but off by default.
- **Scheduling**: OR-Tools CP-SAT, goal-first lexicographic with priority tiers, CVaR weather risk, stability-aware replanning that only proposes worthwhile changes, and an independent validator.
- **Screens**: Today (unified timeline and "did you do it?" feedback), Plan (activities, calendar import, commitments), Radar (observed vs predicted, motion, per-activity rain risk), Insights (week calendar, alternatives, risk, explanations, learned preferences), You (preferences, connected accounts, privacy).
- **Optional extras**: a Gemini assistant (language only), email + password accounts (`AUTH_MODE=token`), and Alembic migrations.

Not included: reinforcement learning (out of scope). Data-dependent: LambdaMART activation, ConvLSTM and completion prediction (see [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)).

## Run it

```bash
# backend (Python 3.10–3.12), from the repo root
python3 -m venv backend/.venv && source backend/.venv/bin/activate
pip install -r backend/requirements.txt
cp backend/.env.example backend/.env      # add your WEATHERAPI_KEY
python -m backend.migrate                 # optional locally; required before production starts
python -m backend.dev                     # http://localhost:8000, docs at /docs
# optional: pySTEPS / LightGBM (see backend/requirements-research.txt for the macOS OpenMP setup)

# frontend
pnpm install && pnpm dev                  # http://localhost:8443

# tests (offline, ~15 s)
pip install pytest && python -m pytest

# evaluations (seeded; labelled SYNTHETIC / SIMULATED)
python -m backend.evaluation.solver_benchmark --instances 40 --seed 11
python -m backend.evaluation.preference_sim --users 50 --questions 10 --rounds 40
python -m backend.evaluation.preference_sim --profiles --seeds 5
python -m backend.evaluation.radar_eval --lat 47.61 --lon -122.33 --start 2026-11-24T17:00 --hours 3  # REAL archive
```

## Deploy

Railway (API + web + Postgres): see [DEPLOY_RAILWAY.md](DEPLOY_RAILWAY.md). The same Dockerfiles
(`backend/Dockerfile`, `Dockerfile.frontend`) work on any container host.

## Documentation

| File | Contents |
|---|---|
| [backend/README.md](backend/README.md) | configuration, environment variables, running, tests |
| [ARCHITECTURE.md](ARCHITECTURE.md) | components, data model, failure handling |
| [ALGORITHMS.md](ALGORITHMS.md) | formulations: availability, features, utility, CP-SAT |
| [API_DOCUMENTATION.md](API_DOCUMENTATION.md) | endpoints, implemented and planned |
| [EVALUATION.md](EVALUATION.md) | measured results and how to reproduce them |
| [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) | phases, status, blockers |
