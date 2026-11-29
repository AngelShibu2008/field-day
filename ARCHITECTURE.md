# Architecture

Sunpocket is a React + Vite frontend (`src/`) and a FastAPI backend (`backend/`) backed by
SQLite (PostgreSQL-compatible schema). This file describes what exists today; planned work is
in [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md).

## Pipeline (Phase 1)

```mermaid
flowchart LR
  W[WeatherAPI<br/>forecast + current] -->|retry, validate,<br/>normalize| S[(forecast_snapshots)]
  A[(availability rules<br/>+ exceptions)] --> C
  G[(goal: duration, frequency,<br/>buffers, recovery)] --> C
  S --> C[Candidate generator<br/>15-min stride, hard limits]
  C --> F[Feature snapshot v2]
  F --> U[Ranker<br/>utility · or LightGBM if active]
  U --> O[CP-SAT optimizer<br/>+ greedy baseline]
  O --> V{Independent<br/>validator}
  V --> P[(plans, candidates,<br/>sessions, optimization_runs)]
  P --> E[Deterministic<br/>explanations]
  P --> I[.ics export]
```

| Stage | Module | Interface |
|---|---|---|
| Provider | `services/weather.py` | `WeatherAPIClient(key, transport=…, sleep=…)`; `get_client()` / `set_client()` injection seam; `get_forecast(db, location)` returns a cached or fresh `ForecastSnapshot` (stale fallback on outage) |
| Interval algebra | `services/intervals.py` | `merge`, `subtract`, `shrink`, `clip` on half-open integer intervals |
| Candidates | `services/candidates.py` | `generate(forecast, rules, exceptions, duration, limits, preferred, stride, now, horizon, before, after) -> list[CandidateDraft]` |
| Ranking | `services/utility.py`, `services/ranker.py` | `score(features, preferred) -> list[float]`; `utility(features, preferred, activity) -> UtilityResult` with exact contributions |
| Optimization | `services/optimizer.py` | `solve(cands, Constraints) -> OptimizationResult`, `greedy(...)`, `validate(...)` |
| Orchestration | `services/planner.py` | `build_plan`, `refresh_plan`, `accept_plan`, `explain_plan`, `build_candidates`, `score_drafts` |
| Explanations | `services/explain.py` | pure functions over model outputs |
| Export | `services/ics.py` | `plan_to_ics(plan) -> str` |
| HTTP | `routes/setup.py`, `routes/plans.py` | see [API_DOCUMENTATION.md](API_DOCUMENTATION.md) |

Each stage is a plain function or class with explicit inputs, so it can be tested without
the database or the network (`backend/tests/`).

## Phases 2–4: radar, uncertainty, personalization

```mermaid
flowchart LR
  MR[NOAA MRMS PrecipRate<br/>GRIB2] -->|decode, crop,<br/>reproject| RF[(radar_frames)]
  RF --> NC[Nowcasts<br/>persistence · optical flow · STEPS*]
  NC -->|fused rain prob.,<br/>radar features| C[Candidates]
  OM[Open-Meteo ensemble<br/>31 members] --> SE[ScenarioEvaluator<br/>q, u, loss per member]
  C --> BR[Bayesian pairwise ranker<br/>+ Thompson sample]
  BR --> O[CP-SAT goal-first<br/>+ CVaR + stability]
  SE --> O
  O --> V{Validator}
  V --> P[(plans, impressions)]
  P --> FB[Feedback: interactions → rewards,<br/>A/B comparisons] --> BR
  P --> RP[Replanning<br/>threshold + safety]
```

| Module | Role |
|---|---|
| `services/radar/grid.py` | ecCodes decode, NaN flags, crop, aeqd reprojection, colour ramp |
| `services/radar/provider.py` | `RadarProvider` protocol; `MRMSProvider` (listing, download-once, frame store); `FixtureRadarProvider` (tests) |
| `services/radar/nowcast.py` | persistence, Farnebäck + phase correlation, semi-Lagrangian advection, pySTEPS wrapper, point products |
| `services/radar/service.py` | frame buffer → nowcasts (cached), API payloads, PNG overlays, candidate radar features + fusion |
| `services/ensemble.py` | Open-Meteo client → `EnsembleForecast` (member ids, units, issued_at, missing masks) |
| `services/scenarios.py` | ScenarioEvaluator (candidate × member feasibility, utility, exposure, loss) |
| `services/optimizer.py` | lexicographic / trade-off CP-SAT, CVaR, lock conflicts and repair, input + schedule validation |
| `services/risk.py`, `services/alternatives.py` | risk reports, profiles, alternatives, what-if, solver comparison |
| `services/replan.py` | rolling-horizon replanning, idempotency, per-plan lock, monitoring intervals, background worker |
| `services/preferences.py` | features φ, prior from settings, MAP + Laplace, BALD calibration, Thompson ranker, impressions, rewards |

\* STEPS requires pySTEPS (not installable on this Mac without libomp); it degrades to "unavailable".

New tables: `recommendation_impressions`, `interaction_events`, `reward_events`,
`preference_comparisons`, `preference_posteriors`, `ensemble_snapshots`, `risk_evaluations`,
`replanning_events`, `radar_frames`, `nowcast_runs`; plus `plans.ensemble_snapshot_id`,
`plans.profile`, `sessions.outcome`. Arrays (ensemble members, radar frames) live in
`backend/data/` (git-ignored), not in the database.

## Language layer and calendar (optional)

```mermaid
flowchart LR
  U[User message] --> G[Gemini<br/>function calling]
  G -->|validated args| T[14 tools]
  T --> S[Real services:<br/>weather, planner, CP-SAT, explain]
  S --> G
  T -->|propose_schedule_change| P[(assistant_proposals)]
  P -->|user confirms| V[planner.move/add/remove<br/>+ constraint checks]
  GC[Google freeBusy] -->|busy UTC intervals| C[Candidate generator]
  V --> E[Google event write<br/>after confirmation]
```

| Module | Role |
|---|---|
| `services/assistant/llm.py` | `LLMProvider` protocol; `GeminiProvider` (google-genai); rate limiter; `llm_usage` logging |
| `services/assistant/tools.py` | tool registry, Pydantic argument validation, structured errors |
| `services/assistant/proposals.py` | deterministic target selection, proposal storage, apply-with-revalidation |
| `services/assistant/guard.py` | quote verification for extraction; number check for explanations |
| `services/assistant/agent.py` | chat loop, extraction, explanation workflows |
| `services/google_calendar.py` | OAuth, token refresh/revocation, freeBusy sync, app-owned events |
| `services/crypto.py` | Fernet encryption of tokens and PKCE verifiers |
| `services/alerts.py` | NWS active alerts (informational) |

The LLM sees tool results only: no calendar titles or attendees (only busy intervals are ever
fetched), no tokens. It can't write to the database except through `propose_schedule_change`
and `record_user_feedback`, both of which create *pending* records that the user confirms.

## Data model

| Table | Holds |
|---|---|
| `users` | auth subject (dev: the `X-User-Id` header), timezone |
| `locations` | name, coordinates, IANA timezone, provider reference |
| `preferences` | per user + location: hard `limits` and soft `preferred` (JSON, validated by Pydantic) |
| `availability_rules` / `availability_exceptions` | weekly local intervals; dated available/blocked intervals |
| `goals` | activity, duration, sessions per week, separate days, recovery, prep/travel buffers, daily limit |
| `forecast_snapshots` | normalized forecast JSON with `issued_at`, `retrieved_at`, and per-hour valid times |
| `plans` | status (draft → proposed → accepted → superseded), version, parent plan, ranker, snapshot |
| `candidates` | every window considered: times, feature snapshot (schema version stored), utility breakdown, eligibility, violations, score, rank |
| `sessions` | selected candidate, locked flag, explanation, alternatives |
| `optimization_runs` | solver, status, objective, best bound, runtime, shortfall, greedy baseline, constraint parameters |
| `feedback` | explicit ratings (training data for later phases) |
| `model_versions` | learned ranker artifacts, feature schema, metrics |

Timestamps are stored in UTC (epoch seconds for windows); local time is used only for
availability, daylight and display. Feature snapshots are stored as they were when the plan was
generated, which prevents future-data leakage when they are later used for training.

Schema changes are additive and applied at startup by `db.ensure_schema` (columns must be
nullable or have a server default). Alembic replaces this in Phase 5.

## Failure handling

| Failure | Behaviour |
|---|---|
| Provider timeout / 429 / 5xx | retried with exponential backoff and jitter (`Retry-After` honoured); then a clean 502 |
| Provider down, cached forecast exists | plan built from the cached snapshot; the plan notes say so |
| Locked sessions conflict | reported in the plan notes; the largest chronological consistent subset is kept |
| Goal can't be met | partial schedule; shortfall is a slack variable and the reason is in the notes |
| Solver returns an invalid schedule | impossible by construction; `validate` re-checks every schedule and the request fails loudly if it ever does |
| Missing optional weather fields | value 0 with a `*_missing` indicator; never treated as "no rain" in hard limits |

## Security

The WeatherAPI key never leaves the server: it is redacted from provider error messages, never
included in exception text (httpx errors can contain the URL), and the `httpx` logger is set
to WARNING because its INFO lines include request URLs. Authentication is a development
placeholder (`X-User-Id`); every user-specific route checks ownership.

### Tables added for the assistant and calendar

`calendar_connections` (encrypted tokens, granted scopes, status), `oauth_states` (hashed state,
encrypted PKCE verifier, expiry, single use), `calendar_busy_intervals` (UTC epochs only),
`calendar_events` (events this app created; the only ones it will change), `llm_usage`
(tokens, latency, status per model call), `assistant_proposals` (pending → applied / rejected /
expired / failed), `feedback_observations` (proposed → confirmed / rejected).
