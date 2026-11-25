# Evaluation

Only measured results appear here. Each is labelled **synthetic** (generated test instances or
fixture weather) or **real** (live WeatherAPI data). Nothing below is a model-quality claim
about forecasting or personalization; those evaluations need the data described in
IMPLEMENTATION_PLAN.md and haven't been run.

## How to reproduce

```bash
python -m pytest                         # whole suite, offline, deterministic seeds
python -m pytest backend/tests/test_optimizer.py -v
```

## Phase 1 results (2026-11-24, Python 3.11, OR-Tools 9.15, macOS arm64)

| Check | Data | Result |
|---|---|---|
| Test suite | synthetic | **75 passed**, 0 failed |
| CP-SAT optimality vs exhaustive enumeration | synthetic: 25 seeded random instances (3–9 candidates, random buffers, recovery 0/60/240 min, daily limit none/1/2, target 1–4) | CP-SAT objective equals the brute-force optimum on **25/25**; every schedule passes the independent validator |
| Greedy vs CP-SAT | same 25 instances | greedy objective ≤ CP-SAT objective on 25/25; a constructed instance shows greedy scheduling 1 session where CP-SAT schedules 2 |
| Interval subtraction vs set difference | synthetic: 300 seeded random cases | identical on 300/300 |
| DST handling (America/Los_Angeles) | synthetic fixture days 2026-03-08 and 2026-11-01 | missing wall times skipped; fall-back hour resolved to the first occurrence; durations exact |
| Solver runtime on a real week | real: Seattle, 3-day forecast + 4 tentative days; two plans with 202 and 214 candidates | OPTIMAL in 46 ms and 99 ms (one run each) |

## Assistant and calendar integration (2026-11-24)

| Check | Data | Result |
|---|---|---|
| Test suite | synthetic (fake Google, fake LLM, fixture weather) | **103 passed**, 0 failed (3 consecutive runs) |
| Gemini model availability | real: `models.list` with the configured key | `gemini-3.8-flash` and other Flash models listed |
| Gemini generation | real | **not measured**: every call returned 402 (prepayment credits depleted); the app degraded as designed (503 for chat, deterministic explanation, plans unaffected) |
| Google OAuth request | real: consent URL with the configured client | accepted by Google (redirect to sign-in, no client/redirect/scope error); token exchange not exercised against real Google |
| End-to-end UI | real weather + scripted model + fake Google token/Calendar endpoints | connect → allow writing → add runs → ask → propose → confirm all passed in headless Chrome |

## Optimizer corrections, Phase 3 and Phase 4 (2026-11-24)

| Check | Data | Result |
|---|---|---|
| Test suite | synthetic | **183 passed**, 0 failed, 0 skipped (final count including Phase 2 and monitoring; 2 consecutive runs) |
| Lexicographic CP-SAT vs exhaustive enumeration | synthetic: 25 seeded instances | session count and utility equal the brute-force lexicographic optimum on **25/25**; `lexicographic_optimal` true on all |
| Legacy penalty objective | synthetic: seeded search over 4000 instances | counterexamples exist (3 found; e.g. seed 1993); the penalty model schedules 2 of 3 sessions where 3 were feasible |
| CVaR CP-SAT vs exhaustive enumeration | synthetic: 15 seeded instances (3–7 windows, 5 scenarios, α ∈ {0.8, 0.9}, λ ∈ {0.3, 1, 2}) | equal on **15/15**; reported CVaR equals the exact formula |
| CVaR formula | hand-computed examples | 5/5 equal |
| Sub-minute overlap | constructed | 15 s overlap rejected by solver and validator |

### Solver comparison — SYNTHETIC

`python -m backend.evaluation.solver_benchmark --instances 40 --seed 11`. 40 instances, 7 days,
3–6 windows per day, target 3–5, 20 correlated scenarios, λ = 0.5, α = 0.9. The means come from
one run.

| Solver | Scheduled | Violations | Σ score | Expected scenario utility | Expected weather-OK sessions | Scenario shortfall | CVaR₀.₉ | P(goal met) | Median ms |
|---|---|---|---|---|---|---|---|---|---|
| Greedy | 4.15 | 0 | 3.747 | 2.307 | 2.556 | 1.594 | 2.825 | 0.124 | 0.1 |
| CP-SAT, penalty objective | 4.15 | 0 | 3.747 | 2.307 | 2.556 | 1.594 | 2.825 | 0.124 | 7.4 |
| CP-SAT, lexicographic | 4.15 | 0 | 3.747 | 2.307 | 2.556 | 1.594 | 2.825 | 0.124 | 13.4 |
| CP-SAT, stochastic (expected utility) | 4.15 | 0 | 3.427 | **2.887** | **3.509** | **0.641** | 1.925 | **0.513** | 13.8 |
| CP-SAT, CVaR (λ = 0.5) | 4.15 | 0 | 3.545 | 2.665 | 3.159 | 0.991 | **1.813** | 0.309 | 21.2 |
| CP-SAT, CVaR + stability | 4.15 | 0 | 3.425 | 2.488 | 3.045 | 1.105 | 1.925 | 0.239 | 20.9 |

How to read it:
- On these instances greedy, penalty and lexicographic tie. The penalty failure needs the
  specific structure in the counterexample.
- Scenario-aware solvers trade forecast score for robustness. Expected utility maximizes the
  mean outcome; CVaR minimizes the bad tail.
- Stability costs some of that, by design, because it keeps the randomly chosen "current" sessions.

### Real end-to-end run (live WeatherAPI + live Open-Meteo GFS025, Seattle, 2026-11-24 14:24 PT)

One run, temporary database. Goal: 4 × 45 min, 10 h recovery. 203 candidates, 140 eligible.
The ensemble had 31 members (control + 30) and none were dropped. Run initialisation was
1795521600 (from `meta.json`), with 3-hourly native resolution.

| Solver | Scheduled | Σ score | Expected scenario utility | Expected OK sessions | CVaR₀.₉ | P(goal met) | ms |
|---|---|---|---|---|---|---|---|
| Greedy | 4 | 1.906 | 2.023 | 2.581 | 2.968 | 0.097 | 0.4 |
| CP-SAT penalty | 4 | 1.906 | 2.074 | 2.548 | 3.000 | 0.097 | 19.6 |
| CP-SAT lexicographic | 4 | 1.906 | 2.023 | 2.581 | 2.968 | 0.097 | 34.7 |
| CP-SAT stochastic | 4 | 1.309 | 2.426 | 2.968 | 2.323 | 0.323 | 35.1 |
| CP-SAT CVaR | 4 | 1.621 | 2.223 | 2.806 | **2.000** | 0.161 | 67.5 |
| CVaR + stability | 4 | 1.621 | 2.240 | 2.806 | 2.000 | 0.161 | 60.3 |

The plan (CVaR, goal-first) was `OPTIMAL` and lexicographically optimal, taking 42 ms + 42 ms.
In ensemble terms, 4 of 4 runs stay weather-OK in 5/31 members, 3 in 15/31 and 2 in 11/31.
These are ensemble frequencies, not calibrated probabilities. An immediate replan with an
unchanged forecast returned `not_worth_it` (improvement 0.000 < 0.05).

### Personalization — SIMULATED users

`python -m backend.evaluation.preference_sim --users 50 --questions 10 --rounds 40 --seed 7`.
Synthetic users with hidden θ* ~ N(0, 2²I) answer Bradley–Terry questions about 40 random windows.

| After n answers | 0 | 2 | 4 | 6 | 8 | 10 |
|---|---|---|---|---|---|---|
| Held-out pairwise accuracy, active (BALD) | 0.50 | 0.630 | 0.691 | 0.722 | 0.755 | **0.770** |
| Held-out pairwise accuracy, random pairs | 0.50 | 0.644 | 0.678 | 0.709 | 0.727 | 0.739 |

The final cosine(θ̂, θ*) is 0.703 for active vs 0.644 for random.

Bandit, 40 rounds × 30 random windows, reward noise sd 0.15:

| Policy | Cumulative regret | Mean regret, last 10 rounds |
|---|---|---|
| Thompson sampling (λ = 1) | 7.32 | 0.074 |
| Greedy posterior mean | **6.11** | **0.064** |
| Static prior (no learning) | 23.52 | 0.606 |

In this simulation greedy beat Thompson sampling. The random 30-window offers already give
greedy free exploration, so TS's extra exploration costs more than it gains here. Both learning
policies beat no learning by a wide margin. No real-user personalization results exist yet.

### Radar (Phase 2)

| Check | Data | Result |
|---|---|---|
| Radar tests | synthetic GRIB2 written with ecCodes, moving Gaussian cells | 14 passed: decoding and metadata, −1/−3 → NaN, crop and reprojection round trip, motion 10 m/s east recovered within 25 %, advection 17 of 18 expected cells, arrival time, missing-data propagation, chronological checks, download-once caching |
| Motion estimation accuracy | synthetic, 5 velocities | 10 → 9.7 m/s, 5 → 4.85, 15 → 14.5, 8 north → 7.74 (0°), (−12, 6) → 13.1 m/s at 297° (true 13.4 at 297°) |
| Live MRMS | real: Seattle, 2026-11-24 ~14:40 PT, light rain | 7 frames at 10-min spacing, 100 % coverage, point 0.36 mm/h, max 6.7 mm/h; first request 9.3 s (download + decode), cached 0.3–0.5 s; motion ≈ 1.5–2.3 m/s toward E–NE; 12 predicted frames; NWS returned 4 active alerts |
| Nowcast skill (MAE, CSI, POD, FAR, arrival error) | — | **not measured** — needs an archive of consecutive MRMS frames to verify forecasts against later observations |

## Baseline comparisons not yet available

| Comparison | Needs |
|---|---|
| Persistence vs optical flow vs STEPS vs ConvLSTM | MRMS ingestion (Phase 2) and archived radar |
| Bradley–Terry vs LambdaMART on real feedback (NDCG@K, MRR, pairwise accuracy) | logged real impressions and feedback; LightGBM also needs `libomp` on macOS |
| Ensemble frequency calibration (reliability diagram, Brier) | verification against observed weather over weeks |
| Rolling horizon / RL over a season | a weather-replay simulator (Phase 6) |
