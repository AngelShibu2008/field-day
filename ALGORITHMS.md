# Algorithms

Implemented algorithms with their exact formulations. Planned ones are listed at the end and are
**not** running.

## 1. Availability and candidate generation

Per local day *d*:

```
A(d) = merge(weekly rules for weekday(d) ∪ "available" exceptions on d) − "blocked" exceptions on d
U(d) = shrink(A(d), before = prep + travel, after = travel)
E(d) = U(d) ∩ [sunrise, sunset]          (only when daylight is required)
```

`merge` sorts then sweeps (O(n log n)); `subtract` is a two-pointer sweep over both sorted lists
(O(n + m) after sorting). A window starts every `stride` minutes (default 15) on the grid
inside each interval of E(d). Its exercise interval is `[s, s + duration)` and its occupied
(busy) interval is `[s − before, s + duration + after)`.

Local times are built with `datetime.combine` on the wall clock and checked by round-tripping
through UTC. Wall times that don't exist (DST spring-forward) are skipped, and ambiguous ones
(fall-back) take the first occurrence. Durations are real elapsed seconds.

**Hard single-session constraints** are evaluated over every forecast hour that overlaps the
window: rain and snow probability, wind, optional gust and precipitation-amount limits,
feels-like range, daylight. A window failing any of them is stored as ineligible, with its
reasons.

**Tentative days** (inside the planning horizon but past the provider's forecast) get no
weather-limit evaluation and no invented weather. They carry placeholder hour values only so
feature vectors keep a fixed shape, plus `forecast_available = 0`.

## 2. Features (schema v2)

30 features: temperature (mean, feels-like mean/min/max, Gaussian comfort), precipitation
(max rain/snow probability, expected mm over the window), wind and gust, humidity, UV,
cyclical start time (`sin`, `cos` of 2π·minute/1440), weekday, days ahead, minutes after
sunrise / before sunset, daylight margin, distance from the ideal range, time-of-day
preference match, duration, forecast availability. Optional inputs use 0 with a `*_missing`
indicator. Expected precipitation is Σₕ mmₕ · overlapₕ / 3600 s.

## 3. Deterministic utility (ranking Layer A)

Component scores in [0, 1]:

| Component | Score |
|---|---|
| Temperature | `s_T = exp(−(T_feels − T_ideal)² / (2σ²))`, T_ideal = middle of the preferred range, σ = user tolerance or (range width / 2 + 3 °C) |
| Precipitation | `s_P = (1 − p) · exp(−mm / 2)`, p = max(rain, snow) probability |
| Wind | `s_W = 1 / (1 + (max(wind, 0.7·gust) / 25)²)` |
| Daylight | `s_D = min(1, margin / 60 min)` |
| Time of day | `s_H = 1` in a preferred bucket, else 0.25 (weight 0 when no preference is set) |

`U = Σ wᵢ sᵢ / Σ wᵢ`. The weights are the user's soft preferences times an activity profile
(e.g. cycling ×1.6 on wind). Contributions `wᵢ sᵢ / Σ wᵢ` sum exactly to U, so explanations
are exact. Tentative windows have unknown weather components fixed at 0.5 and
`U ← 0.6 · U` (a documented confidence factor, not a probability).

## 4. Schedule optimization (CP-SAT)

One Boolean `xᵢ` per offered window. Times are **integer seconds** from the earliest busy start,
and the validator uses the same half-open intervals, so solver and validator can't disagree
(earlier versions floored to minutes, which let a 15-second overlap through; fixed and tested).

**Mandatory constraints (never relaxed)**

```
NoOverlap(busyᵢ if xᵢ)                       busy = [start − prep − travel, end + travel)
NoOverlap([startᵢ, endᵢ + recovery) if xᵢ)
Σ_{i ∈ day d} xᵢ ≤ max_per_day               (1 when "separate days"; never raised for locks)
xᵢ = 0 for windows that fail a hard weather/daylight/calendar limit (they are not offered)
```

**User locks**: `xᵢ = 1`. Locks are never dropped automatically. Mutually incompatible locks or
locks above the daily limit return `LOCK_CONFLICT` with structured conflicts (API: 409
`lock_conflict`). With explicit `repair_locks=true`, a separate CP-SAT problem keeps the
**maximum-cardinality** feasible subset of locks (ties → higher score) and reports what it unlocked.
(The old earliest-start greedy repair was not maximum-cardinality: A 8–12, B 9–10, C 11–12 kept
only A.) A lock on a window that now breaks a weather limit is kept and flagged
`locked_unsafe` (needs the user's decision).

**Relaxable**: the weekly goal (slack `s` = unmet sessions) and every soft preference.

**Goal-first lexicographic optimization (default)**

```
Stage 1:  maximize Σ xᵢ                                → n*   (s* = target − n*)
Stage 2:  Σ xᵢ ≥ n*,  maximize  U(x) − λ·CVaR(x)       (U = Σ gᵢ xᵢ)
```

Goal completion has absolute priority over utility, weather risk and stability.
`lexicographic_optimal` is reported true only if stage 1 was proven optimal (and stage 2 too);
on a stage-1 timeout the best count found is used and the result says it isn't proven. If
neither stage finds a solution, the fallback keeps the locked sessions only, and that fallback is
validated like any other result.

*Why not a penalty?* The earlier single objective `Σ round(1000·uᵢ)xᵢ − 1001·s` only outweighs
one window's gain. Counterexample (test `test_counterexample_penalty_prefers_fewer_sessions`,
found by seeded search): 24 h recovery, target 3. A great window late on day 0 blocks day 1, so
it scores 2.0 − 1.001 = 0.999 with two sessions, beating the only three-session plan
(utility 0.2). The penalty model is kept only as the `deterministic` comparison baseline.

**Trade-off mode** (`mode="tradeoff"`): `maximize U(x) − w·s − λ·CVaR(x)` with a configurable
`w`. Here a strongly risk-averse user can accept fewer sessions for robustness (tested).

**Integer scaling**: utilities ×10⁶; with M scenarios of weight 1/M the objective is multiplied
by M; the CVaR coefficient is `round(10⁶·λ/(1 − α))`, which is exact for α = 0.9. Non-uniform
scenario weights use `round(p_w·10⁴)`.

**Input validation** (rejected with 422): duplicate keys, non-integer or empty intervals, busy
intervals that don't contain the session, scores outside [0, 1] or not finite, negative target
or recovery, daily limit < 1, malformed scenario rows/probabilities.

**Independent validator** (`validate_schedule`, run after every result, fallbacks included) returns
structured errors: `duplicate`, `interval`, `horizon`, `calendar_conflict`, `weather`,
`locked_unsafe` (needs decision), `overlap`, `recovery`, `daily_limit`, `too_many`,
`lock_missing`.

A greedy baseline (highest score first, keep if valid) is solved on the same input for comparison.

## 5. Explanations

- *Why this time*: component contributions from §3 (exact).
- *Why not that higher-ranked time*: the first binding constraint against the chosen schedule
  (busy-interval overlap, recovery, daily limit). Otherwise "the goal is already met by a
  combination with a higher total", which holds because CP-SAT maximizes the total.
- *Why not at all*: the hard-limit violations stored with the candidate.

## 6. Weather provider resilience

Retry delay for attempt k: `min(base·2ᵏ, max) · U(0.5, 1)` (jitter), or `Retry-After` when
the provider sends it. A minimum interval between requests guards against bursts.

## 7. Calendar busy time

freeBusy intervals for the horizon are merged (§1 `merge`) and stored as UTC epochs. Per local
day they are converted to wall-clock minutes (end rounded up to the minute, clipped to the day)
and subtracted together with blocked exceptions **before** `shrink` applies the preparation and
travel buffers, so buffers can never overlap a calendar event.

## 8. Assistant guards (LLM output is checked, not trusted)

- **Quote verification**: extraction schemas pair every value with a quote. A value is kept only
  if its normalized quote (case, punctuation and whitespace ignored) is a substring of the
  normalized user message.
- **Number check**: a Gemini-written explanation is accepted only if every number in it belongs
  to the allowed set built from the facts: the raw values, their rounded forms, ×100 for values
  in [0, 1], 12-hour forms of times, and small counts 0–7. Otherwise the deterministic text is
  returned.
- **Deterministic proposals**: for "warmer / drier / calmer / earlier / later / best", the
  backend filters the plan's eligible, future, compatible candidates (same day by default) to
  those strictly better on the criterion and takes the best by that criterion, then by utility.
  Days without a forecast are excluded from weather criteria. If none qualifies, it says so.
- Confirmation re-runs `planner.move_session` / `add_session` / `remove_session`, which re-check
  ownership, plan version, start time and every constraint.

## 9. Ensemble scenarios and CVaR (Phase 3)

**Normalization** (`services/ensemble.py`, `EnsembleForecast`). Open-Meteo returns
`<var>` plus `<var>_member01…30` for GFS025 (31 members in the docs). The unnumbered series is
**not** the ensemble mean: on 2026-11-24 it differed from the 30-member mean by 0.55 °C on
average (max 2 °C), always inside the member range. So it is treated as the control member
(`"control"`). Member identity is preserved across variables: a member missing from any
required variable is dropped from all of them and recorded in `dropped_members`. Timestamps must
be strictly increasing. Model run time (`issued_at`) and native resolution (GEFS: 3-hourly;
hourly values are provider-interpolated) come from `/data/ncep_gefs025/static/meta.json`.
Missing values stay `None`.

**ScenarioEvaluator** (`services/scenarios.py`). For window c and member w, using only w's
trajectory: instantaneous variables from hours within ±30 min of the window, precipitation from
every hour overlapping it (exposure = Σ mm·overlap fraction).

```
q[c,w] = 1  if rate ≤ wet threshold, wind ≤ max, gust ≤ max (if set), feels-like in range
         0  if any fails;  None if the member lacks data (optimizer: 0, conservative)
u[c,w] = Layer-A utility with member weather;  realized = q·u;  loss[c,w] = 1 − q
```

Summaries: expected utility, feasibility **fraction** (an ensemble frequency, *not* a calibrated
probability; calibration hasn't been validated), expected precipitation exposure, utility s.d.,
coverage. Columns are the ensemble's `member_ids` for every candidate.

**CVaR** (Rockafellar–Uryasev). `L_w = max(0, target − Σᵢ xᵢ q_iw)`,
`CVaR_α = η + Σ p_w max(L_w − η, 0)/(1 − α)` with `p_w = 1/M` (assumption: members are
exchangeable). In CP-SAT: `L_w ≥ target − Σ q_iw xᵢ`, `z_w ≥ L_w − η`, `L_w, z_w, η ≥ 0` integers
(losses count sessions, so the optimal η is an integer). Verified against exhaustive enumeration
(15 seeded instances) and hand-computed examples.

**Profiles** (alternative schedules): balanced (λ = 0.5), weather-first (weather components only,
expected scenario utility), convenience-first (preferred times + sooner days, λ = 0),
reliability-first (score × feasibility fraction, λ ≥ 1.5), stability-first (large modification
cost). Hard constraints are identical in all of them.

**What-if**: forcing a requested window and re-solving reports feasibility, objective difference,
goal achievement, weather risk and the required changes (removed/added sessions). Ineligible
windows are refused, because hard limits are never relaxed.

## 10. Rolling-horizon replanning (Phase 3)

Modification cost for each accepted future session j that isn't kept:
`c_j = β·(0.25 + 0.75·e^{−h_j/τ})` (h = hours until it starts, τ = 24 h, β = STABILITY_WEIGHT), so
near-term changes cost more. Implemented as a keep-bonus on the matching window (equivalent up to
a constant). Locked sessions are forced and never moved. Sessions already started and not
cancelled count toward the goal.

Both schedules are scored on the **new** forecast with the same function:
`value = Σ posterior-mean utility − λ·CVaR − modification cost`. Posterior means are used, not
Thompson samples, so exploration can't look like improvement. A new version is *proposed* (never
applied) if a current session now breaks a hard limit, if it closes a goal gap, or if the value
improves by more than REPLAN_IMPROVEMENT_THRESHOLD. Otherwise it is discarded and the decision
logged. Each result reports original vs proposed: objective, expected utility, CVaR and
goal-probability differences, modified sessions, and reasons. Idempotency keys replay results;
`expected_version` mismatches return 409; a per-plan lock serializes concurrent requests.
Monitoring: every 15 min within 3 h of a run, hourly within a day, otherwise
REPLAN_INTERVAL_SECONDS.

## 11. Personalization (Phase 4)

**Features** φ ∈ [0,1]⁸: the four Layer-A weather component scores and one-hot start buckets
(morning, midday, afternoon, evening).

**Model**: `utility = offset + θ·φ/K` (K = 6), `P(A ≻ B) = σ(θ·(φ_A − φ_B))` (Bradley–Terry),
rewards `r ~ N(offset + b + θ·φ/K, s_k²)` (Linear TS), with s = 0.5 for accepted/added (weak) and
0.25 otherwise. Prior `θ ~ N(μ₀, 2² I)`, `b ~ N(0, 3²)`. μ₀ is built from the manual preferences and
the activity profile so that **with no data the model equals Layer A exactly** (tested).
Inference: MAP by damped Newton (the negative log posterior is strictly convex), Laplace
covariance `Σ = H⁻¹`.

**Rewards** (v1, stored after the raw `interaction_events`): completed 1.0, accepted/added 0.6,
removed 0.2, weather-cancelled 0.0, rated r/4. A move is a revealed comparison (new ≻ old,
weight 0.5). Calendar cancellations, "didn't go", viewed and **missing feedback produce no reward**
(never negative). Only the latest reward per window counts.

**Active comparisons**: BALD expected information gain `H[E p] − E[H p]` over 256 Laplace
posterior samples, ×(0.75 + 0.25·isolation) where isolation = max|Δφ|/‖Δφ‖₁ (prefers pairs that
differ in one dimension). Pairs with ‖Δφ‖ < 0.1, already asked, or |cos| > 0.95 to an earlier
question are skipped. A/B sides are randomized. Calibration stops at 12 answers or when EIG < 0.01 nats.

**Thompson sampling**: one θ̃ ~ N(μ, (λΣ)) per plan (seeded, logged). Only eligible windows are
scored, and only those within BANDIT_SAFE_MARGIN of the best posterior mean use the sample, so
exploration never promotes an unsafe or poor window. Impressions (sessions + alternatives served)
are logged per plan; windows never shown are not treated as rejected.

## 12. Multiple activities, jointly optimized

Each goal g (activity, duration, weekly target T_g, recovery r_g, daily limit, priority p_g ∈ {1,2,3},
location, optional weather overrides) gets its own candidates (its location's forecast; location
preferences with the goal's `limits_override`/`preferred_override` on top), its own ranker
(activity-specific Bayesian posterior) and its own ensemble scenarios. One CP-SAT model chooses
all sessions:

```
NoOverlap(busy_i over ALL goals)                         one person, no double-booking
NoOverlap([start_i, end_i + r_g) for i ∈ g)  ∀g           recovery only within an activity
Σ_{i∈g, day d} x_i ≤ max_per_day_g                        per-activity daily limit
Σ_{i∈g} x_i + s_g ≥ T_g                                   per-goal slack
Stage 1: minimize Σ_g w_g s_g,  w_g = (T+1)^(p_g − 1),  T = Σ_g T_g
Stage 2: Σ_g w_g s_g ≤ stage-1 optimum; maximize U − λ·CVaR
CVaR loss per scenario: L_w = Σ_g max(0, T_g − Σ_{i∈g} q_iw x_i)
```

The tier weights make strict priority ordering: one missing high-priority session outweighs any
number of lower-priority ones, since w_{p+1} = (T+1)·w_p > T·w_p. Scenarios stay coherent across
locations because member k of the GEFS ensemble is a single global model run. A location without
ensemble data has its windows counted as unknown (washed out), with a plan note.

Each window keeps its own per-member feasibility and utility as a snapshot (`scenario_q`,
`scenario_u`), so risk reports, alternatives, what-if and replanning all re-evaluate the same
scenarios. Verified against exhaustive enumeration: 30 seeded multi-goal instances (lexicographic)
and 8 with CVaR.

## 13. Google Calendar import → commitments

With `calendar.events.readonly`, `events.list` (`singleEvents=true`, so recurring events expand
into instances) runs for each selected calendar over [now − 1 day, now + horizon + 1 day].
- **Key**: `calendar_id:event_id`, unique per instance, so re-imports upsert and never duplicate.
- **Removed upstream**: events no longer returned inside the window are deleted locally.
- **Failed calendar**: if a calendar can't be read, its previous snapshot is kept untouched.
- **Blocking rules**: `transparency=transparent`, declined (`self.responseStatus=declined`),
  `workingLocation` and `birthday` events don't block. Everything else blocks unless you mark it
  excluded.
- **All-day events**: midnight to midnight in the event's or calendar's timezone.
- **freeBusy fallback**: without event access, freeBusy blocks become untitled "Busy" commitments.
- **Planner input**: blocking, non-excluded commitments enter the planner as exact UTC busy
  intervals, subtracted before buffers. Manual commitments keep their local date and time.
- **After every sync**: accepted future sessions that now overlap a blocking commitment are
  reported, and when anything changed a calendar-triggered replan runs. It can only *propose*.
- **Read-only**: Google events are never modified by import, and titles are never sent to the LLM.

## 14. Radar evaluation, fusion status, ranking pipeline

- **Fusion**: `p = w·p_radar + (1−w)·p_forecast` with `w = 1 − lead/horizon`. This is an
  **unvalidated heuristic**: no weights have been fitted to verification data. It is labelled
  `validated: false` in the API.
- **Frame categories**: observed / deterministic prediction (persistence, optical flow) /
  probabilistic prediction (STEPS ensemble mean). These are shown separately in the UI.
- **Historical evaluation** (`backend/evaluation/radar_eval.py`):
  - data: archived MRMS frames every 10 min;
  - per start time, each method sees only past frames;
  - metrics against the observed frame at each lead: MAE, RMSE, POD/FAR/CSI at 0.5 and
    2 mm/h, Brier score for ≥ 0.5 mm/h, and arrival-time error at the location;
  - probabilities: the STEPS member fraction, or a 3 km neighbourhood fraction for the
    deterministic methods.
- **LambdaMART** (`backend/training/train_ranker.py`):
  - one query group per plan; rows are only the candidates that were actually displayed;
  - graded labels: completed 4, rated r, moved-to or added 3, accepted 2, shown 1,
    moved-away or removed 0;
  - chronological 80/20 split; metrics NDCG@3/5, MRR and pairwise accuracy against the
    utility baseline;
  - activates only with ≥ 40 informative groups, ≥ 8 validation groups and a validation
    NDCG@3 gain ≥ 0.02.
- **Thompson sampling** is **off by default** (`BANDIT_EXPLORATION=0`), because the simulation
  showed no gain over greedy. The posterior mean is used.

## Not implemented (by decision or data)

Reinforcement learning (PPO, Gymnasium) is out of scope by decision. ConvLSTM nowcasting and the
completion-probability model remain optional research extensions: they need archived radar
training data and logged completion outcomes respectively.
