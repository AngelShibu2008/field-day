# fieldday

We are building an intelligent calendar/planner that suggests how to schedule or reschedule outdoor events based on user preferences and real-time weather conditions. Our product helps outdoor enthusiasts, daily commuters, athletes, gardeners, and event planners organize their days with precision.

## What works today

- **Weather**: real WeatherAPI forecasts (retries, rate limiting, validation, stale fallback), Open-Meteo GFS ensemble (31 members) for uncertainty, NOAA MRMS radar for the next 1–2 hours, NWS alerts
- **Candidates**: weekly availability, dated commitments, Google Calendar busy time, buffers, recovery; windows every 15 minutes with hard weather/daylight limits over the whole session; radar-fused rain probability for imminent windows
- **Ranking**: transparent utility with exact contributions → personalized Bayesian pairwise model (learns from quick A/B questions and run outcomes, with uncertainty) and safe Thompson-sampling exploration
- **Scheduling**: OR-Tools CP-SAT, goal-first lexicographic (most runs first, then quality), CVaR weather risk over ensemble scenarios, stability-aware replanning that only proposes changes worth making; greedy and other baselines plus an independent validator
- **Screens**: Today (with "did you go?" feedback), Plan, **Radar** (animated observed → predicted map, motion vectors, point nowcast, alerts), **Insights** (week calendar + five alternative strategies, weather risk + solver comparison + re-check, "why these times" + what-if, preference learning), You
- Optional Google Calendar sync and Gemini assistant; scheduling decisions never come from the LLM

Still planned or blocked (see [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)): pySTEPS ensemble nowcasts and LightGBM (need `libomp` on macOS), Alembic migrations, real authentication, Phase 6 research models (completion model, LambdaMART training, ConvLSTM, PPO).

## Run it

```bash
# backend (Python 3.10–3.12), from the repo root
python3 -m venv backend/.venv && source backend/.venv/bin/activate
pip install -r backend/requirements.txt
cp backend/.env.example backend/.env      # add your WEATHERAPI_KEY
python -m backend.dev                     # http://localhost:8000, docs at /docs

# frontend
pnpm install && pnpm dev                  # http://localhost:8443

# tests (offline, ~15 s)
pip install pytest && python -m pytest

# evaluations (seeded; labelled SYNTHETIC / SIMULATED)
python -m backend.evaluation.solver_benchmark --instances 40 --seed 11
python -m backend.evaluation.preference_sim --users 50 --questions 10 --rounds 40
```

## Documentation

| File | Contents |
|---|---|
| [backend/README.md](backend/README.md) | configuration, environment variables, running, tests |
| [ARCHITECTURE.md](ARCHITECTURE.md) | components, data model, failure handling |
| [ALGORITHMS.md](ALGORITHMS.md) | formulations: availability, features, utility, CP-SAT |
| [API_DOCUMENTATION.md](API_DOCUMENTATION.md) | endpoints, implemented and planned |
| [EVALUATION.md](EVALUATION.md) | measured results and how to reproduce them |
| [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) | phases, status, blockers |
