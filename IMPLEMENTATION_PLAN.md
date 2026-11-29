# Implementation Plan — Adaptive Radar-Aware Exercise Scheduling

This plan extends the existing **Sunpocket** app (FastAPI backend in `backend/`, React + Vite
frontend in `src/`). It is incremental: each phase ends with passing tests and a report.
Status markers: ✅ done · 🚧 in progress · ⏳ planned · ⛔ blocked (reason given).

## 0. Repository inspection (baseline, 2026-11-24)

| Area | Finding |
|---|---|
| Branch / git | `test`, tracking `origin/test`. Uncommitted work from the previous session (7-day planning, plan editing, `backend/dev.py`). Nothing will be pushed without permission. |
| Backend | FastAPI + SQLAlchemy 2 (SQLite at `backend/fieldday.db`), routers `routes/setup.py` and `routes/plans.py`, services `weather`, `candidates`, `ranker`, `optimizer`, `planner`, `explain`, training script `training/train_ranker.py`. |
| Frontend | Single-file React app `src/App.tsx` with a typed client `src/api.ts`. Screens: sign-in, Today, Plan, Review, Weather, You. |
| Database | 12 tables created by `create_all`; no migration tool. The user's local DB already has data, so schema changes must be additive. |
| Config | `backend/.env` (git-ignored) + `backend/.env.example`; frontend `VITE_API_URL`. |
| Tests | **None.** `pytest` at the repo root errors during collection on the teammate script `forecast_test.py` (imports `requests`, prompts with `input()`); it is not a test. |
| Baseline checks | Backend compiles and imports (7 routes registered); `tsc` passes. |
| Python | 3.11 (`aisc` conda env and the scratch venv). OR-Tools 9.15, NumPy, FastAPI install fine. |
| ⛔ LightGBM | Fails to import on this Mac: `libomp.dylib` is missing (`brew install libomp`). The app is unaffected because the learned ranker loads lazily and falls back; training is blocked until libomp is installed. |
| Existing bug | `candidates.evaluate_window` skips only the rain limit for days past the forecast; snow/wind/temperature limits are still applied to placeholder averages. Fixed in Phase 1. |
| LLM use | Phase 1 removed the old Gemini rewrite of explanations (spec: no LLM decisions). The later assistant spec re-adds Gemini strictly as a language layer over the tools; see “Gemini assistant and Google Calendar” below. |

### Reusable components
Interval merge/subtract, availability rules + exceptions, WeatherAPI search/forecast, forecast
snapshots as a cache, plan versioning (draft → proposed → accepted → superseded), locked
sessions, refresh diff, CP-SAT optimizer, session editing endpoints, feedback table.

### Breaking-change risks and mitigations
- **Schema changes on an existing SQLite DB** → additive columns only, applied by an idempotent
  startup migration (`db.ensure_schema`) until Alembic arrives in Phase 5.
- **Candidate stride 30 → 15 min** doubles candidates; CP-SAT handles this easily (tested).
- **Score semantics**: the baseline ranker's min-max normalized score is replaced by an absolute
  utility in [0, 1]. The frontend only displays rank, so nothing breaks.
- **Frontend API** stays backward compatible; new endpoints are additive, spec-named routes are
  added as aliases next to the existing ones.

## Phase 1 — Functional scheduling foundation (✅ 2026-11-24 · 75 tests passing)

| Item | Approach |
|---|---|
| Test harness | `pytest.ini` (testpaths `backend/tests`), temp SQLite per test session, synthetic forecast fixtures **clearly labelled as fixtures**, `httpx.MockTransport` for provider calls. |
| WeatherAPI normalization | `WeatherAPIClient` with injected transport, timeouts, retry with exponential backoff + jitter on timeouts/429/5xx, `Retry-After` support, client-side rate limiting, response validation, key redaction. Extended fields (precip mm, gust, wind direction, humidity, UV, visibility). Snapshots store `issued_at` (provider update time) and per-hour valid times. Stale-snapshot fallback when the provider fails, flagged as stale. |
| Manual availability | Interval algebra moved to `services/intervals.py` (sorted merge, multi-cut subtraction). Preparation + travel buffers and recovery intervals on goals. |
| Candidate generation | 15-minute stride, buffers, daylight, DST-safe local time construction, hard limits evaluated over the whole interval, tentative (provisional) days never get invented weather limits. Feature schema v2 with cyclical hour encoding, missing-value indicators, schema version stored with each snapshot. |
| Nonlinear utility (Layer A) | Gaussian temperature comfort, precipitation/wind/daylight/time-of-day transforms, activity profiles, weighted mean with **exact per-feature contributions**. |
| CP-SAT optimization | Binary variable per candidate, no-overlap on occupied intervals (buffers + recovery), daily limits, locked sessions, slack for unmet goals, scaled integer objective, status/objective/bound/runtime, explicit infeasibility reasons, greedy baseline, independent schedule validator, `optimization_runs` table. |
| ICS export | `GET /api/plans/{id}/export.ics` (RFC 5545, CRLF, escaping, UTC times, tentative status). |
| Basic explanations | Deterministic text from utility contributions; `GET /api/plans/{id}/explain` (why chosen, why higher-ranked windows were not), `GET /api/candidates/{id}/explain`. |
| Spec-named endpoints | `POST /api/plans`, `PATCH /api/plans/{id}/sessions/{sid}`, `PATCH /api/goals/{id}`, `GET /api/weather/{location_id}`, `POST /api/candidates/generate`, `POST /api/candidates/rank`. |
| Frontend | "Why this time?" contribution breakdown, `.ics` download, preparation/travel buffer settings. |
| Docs | `ARCHITECTURE.md`, `API_DOCUMENTATION.md`, `ALGORITHMS.md`, `EVALUATION.md`, README updates. |

Phase 1 found that the user's goal had "separate days" off with no recovery, which lets the
optimizer stack sessions back-to-back. That is correct behaviour for those settings; a
sensible default daily limit for that case is a product decision, still open.

Deliberate deviation: the WeatherAPI client stays **synchronous** (FastAPI runs sync endpoints
in a thread pool, and the planner and DB layer are sync). Async clients arrive with the
background-worker work in Phase 5, where they matter.

## Phase 2 — Real radar intelligence (✅ partial, 2026-11-24)
| Item | Status |
|---|---|
| MRMS discovery (directory index, verified product `PrecipRate`, 2-min files), download once (raw cache bounded), ecCodes decode, −1/−3 flags → NaN, crop, aeqd reprojection (pyproj), frame store (.npz + `radar_frames`), chronological buffer | ✅ live-tested (Seattle) |
| Provider abstraction (`RadarProvider`: MRMS, fixture for tests); `RADAR_PROVIDER=none` disables | ✅ |
| Persistence and Farnebäck optical flow (phase-correlation seeded, confidence-weighted), semi-Lagrangian advection, 5-min steps, point products, arrival time, coverage | ✅ |
| Radar risk features + heuristic radar/forecast fusion → fused rain probability in utility and the rain hard limit for windows inside the nowcast horizon | ✅ |
| Leaflet radar map: animated observed → predicted timeline, opacity, legend, marker, motion vectors, observed/predicted badge, NWS alerts | ✅ |
| pySTEPS ensemble | ⛔ code path implemented; pySTEPS doesn't build on this Mac (Apple clang lacks OpenMP). Fix: `brew install libomp` or `conda install -c conda-forge pysteps`; the endpoint reports unavailable meanwhile |
| WeatherAPI radar tiles | not used: MRMS covers the requirement; WeatherAPI radar availability depends on the subscription and wasn't verified |
| Calibrated radar/NWP fusion | ⏳ needs archived radar + verification data; heuristic baseline documented |

## Optimizer review corrections (✅ 2026-11-24)
Goal-first lexicographic CP-SAT (two stages, honest optimality flag), a trade-off mode, no
automatic lock dropping (structured `LOCK_CONFLICT`, opt-in maximum-cardinality repair),
integer-second intervals, input validation, structured independent validation of every result
(fallbacks too). The legacy penalty objective is kept as a comparison baseline; the
counterexample is in the tests.

## Phase 3 — Probabilistic optimization (✅ partial, 2026-11-24)
| Item | Status |
|---|---|
| Open-Meteo ensemble (GFS025, 31 members) → `EnsembleForecast` (member ids, units, issued_at from meta.json, missing masks, dropped members), cached; arrays in `backend/data/` | ✅ |
| ScenarioEvaluator (per member feasibility, utility, exposure, loss; aligned columns) | ✅ |
| CVaR in CP-SAT (goal-first and trade-off), stochastic expected-utility mode | ✅ verified by brute force |
| Alternative schedules (5 profiles), what-if re-solve, solver comparison | ✅ |
| Rolling-horizon replanning with distance-weighted modification costs, threshold, safety override, idempotency, version checks, per-plan lock, monitoring intervals, background worker (opt-in) | ✅ |
| pySTEPS radar ensemble members as short-range scenarios | ⏳ needs Phase 2 radar |

## Phase 4 — Personalized learning (✅ 2026-11-24)
Pairwise onboarding with BALD active selection, Bradley–Terry + linear-reward posterior (MAP +
Laplace, prior = manual preferences, exact Layer-A equivalence with no data), activity-specific
posteriors, Linear Thompson Sampling with a safe set and seeded logging, impression logging,
interaction → reward pipeline (v1), completion/rating/interaction endpoints, seeded simulation.

## Phase 5 — Calendar and production integration (partial)
✅ Google OAuth, encrypted tokens, freeBusy sync (see below). ✅ Background worker (opt-in,
BACKGROUND_JOBS_ENABLED) for scheduled replanning proposals. ✅ `/api/models/active`,
`/api/metrics` (ADMIN_TOKEN). ⏳ Alembic migrations (additive `ensure_schema` still in use;
alembic is in requirements-research.txt), ⏳ real authentication (dev `X-User-Id` header still
in use), ⏳ deployment config.

## Phase 6 — Research extensions (⏳)
LambdaMART training once enough real feedback exists (⛔ also needs libomp), calibrated
completion model, ConvLSTM (needs archived MRMS training data and a GPU), multi-task neural
ranker, Gymnasium environment + Maskable PPO experiments, ablation studies. None of these will be
described as operational until trained and evaluated.

## Gemini assistant and Google Calendar (✅ 2026-11-24 · 103 tests passing)

| Item | Status |
|---|---|
| Google OAuth 2.0 web-server flow (PKCE S256, single-use 10-min state, offline access, incremental auth) | ✅ |
| Encrypted token storage (Fernet), refresh, `reauth_required` on revoked/expired grants, revoke on disconnect | ✅ |
| freeBusy sync → merged UTC busy intervals → subtracted from availability before buffers | ✅ |
| Event create/update/delete with explicit confirmation, deterministic IDs (idempotent), app-created events only | ✅ |
| Gemini provider (`google-genai` 3.6.1, `gemini-3.8-flash` verified via `models.list`), timeouts, per-user rate limit, `llm_usage` token log | ✅ |
| 14 function-calling tools with Pydantic-validated arguments, all backed by real services | ✅ (radar nowcast, CVaR risk and multi-objective alternatives report "not available") |
| Proposals with confirmation and re-validation at apply time | ✅ |
| Structured preference/feedback extraction with quote verification; feedback stored as *proposed* observations | ✅ |
| Explanations rewritten by Gemini only when every number is in the facts | ✅ |
| NWS active alerts provider | ✅ informational; not yet a hard constraint (Phase 2) |
| Frontend: calendar settings, “Add to Google Calendar”, assistant chat with Confirm/Not now | ✅ |

Blockers and limits found while building it:
- ⛔ **Gemini credits**: every model returns 402 “prepayment credits are depleted” for the configured key, so the assistant has only been tested with a scripted fake model and the live failure path. Add credits in AI Studio to run it for real.
- **Google sign-in** can't be automated here: Google accepted the client ID, redirect URI and both scope sets (the consent request reached Google sign-in with no client/redirect/scope error), but the callback has only been exercised against a fake token server. While the OAuth consent screen is in Testing, only listed test users can connect.
- Bayesian preference learning and contextual bandits (spec §4 routing) don't exist yet, so confirmed feedback observations are stored for Phase 4 rather than updating a model.
- The integration-rules pipeline steps for radar, Bayesian ranking, bandits and CVaR are skipped until their phases land; the assistant says so when asked.
- `backend/.env.example` contains placeholders for planned features (radar, ensemble, RL); the backend ignores them until implemented. Two names were aliased so they work today: `CANDIDATE_INTERVAL_MINUTES`, `OPTIMIZATION_TIMEOUT_SECONDS`.


## Round 3 — multi-activity, Google Calendar import, production (✅ 2026-11-24)

| Priority | Item | Status |
|---|---|---|
| 1 | Google Calendar event import → Plan commitments (read-only scope, recurring/all-day/multi-calendar/timezones, updates/deletions, no duplicates, last-snapshot on failure, exclusions, freeBusy fallback) | ✅ |
| 2 | Unified `/api/timeline` rendered in Today and Insights → Calendar | ✅ |
| 3 | Multiple activity goals (predefined + custom, priority, location, overrides), joint lexicographic CP-SAT + CVaR, activity-specific recovery | ✅ brute-force verified |
| 4 | Activity-specific Bayesian learning and calibration; Thompson sampling off by default | ✅ |
| 5 | Calendar-triggered conflict detection and proposed replanning (manual sync and background) | ✅ |
| 6 | Lexicographic optimality only when both stages proven; per-goal risk, worst-case loss, frequencies labelled uncalibrated; ensemble audit | ✅ |
| 7 | pySTEPS integrated (background computation), observed/deterministic/probabilistic separated, historical MRMS evaluation pipeline with a real run | ✅ (pySTEPS needs OpenMP — see requirements-research.txt) |
| 8 | Gemini multi-goal extraction (quote-verified, confirm-to-apply); token auth (scrypt, signed tokens, logout-all), key rotation, Alembic baseline migration, background calendar sync | ✅ |
| — | LambdaMART pipeline (displayed-only data, graded labels, chronological split, activation gates) | ✅ prepared, **not activated** (insufficient real data) |
| — | ConvLSTM, completion prediction | ⏳ research extensions, need data |
| — | RL / PPO / Gymnasium | ✖ removed from scope by request |

Remaining manual configuration: Google test users (OAuth consent screen in Testing), Gemini
credits, `AUTH_MODE=token` + `SECRET_KEY` for any shared deployment, `llvm-openmp` (conda-forge)
or `libomp` for pySTEPS and LightGBM on macOS, `python -m backend.migrate` before production starts.
