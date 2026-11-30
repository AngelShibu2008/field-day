# API

Base URL `http://localhost:8000`. Every route below except `/api/health` and `/api/auth/*`
needs authentication and returns 404 for another user's resources:
`Authorization: Bearer <token>` (always accepted), or, when `AUTH_MODE=dev` (default, local
development), the `X-User-Id` header (the user is created on first use). Errors are JSON `{"detail": "..."}`. Interactive docs:
`/docs`.

✅ = implemented · ⏳ = planned in a later phase (see IMPLEMENTATION_PLAN.md).

## Accounts

| | Method & path | Notes |
|---|---|---|
| ✅ | `GET /api/auth/mode` | `dev` or `token` |
| ✅ | `POST /api/auth/register` `{email, password (≥ 8 chars incl. a number), name?, timezone?}` | 201 `{token, user}` (`user.display_name` = name); 409 if the email has an account; 422 weak password |
| ✅ | `POST /api/auth/login` `{email, password}` | `{token, user}`; 401 wrong credentials; 429 after 5 failures in 5 min |
| ✅ | `POST /api/auth/logout-all` | invalidates every token of the user (also Google sign-ins) |
| ✅ | `GET /api/auth/google/config` | `{enabled, start_url}` for the Continue with Google button |
| ✅ | `GET /auth/google/login/start?client_key=&tz=` | browser navigation: sets an HttpOnly binding cookie, redirects to Google (`openid email profile`, state, nonce, PKCE S256) |
| ✅ | `GET /auth/google/login/callback` | Google's redirect: checks state + cookie, exchanges the code, verifies the ID token, then redirects to `FRONTEND_URL/#google_code=…` (or `#google_error=<code>`) |
| ✅ | `POST /api/auth/google/complete` `{code, client_key}` | `{status: "signed_in", token, user}` or `{status: "link_required", email, google_name}`; 400 `{code: "expired"}` if used, expired or from another tab |
| ✅ | `POST /api/auth/google/link` `{code, client_key, password, confirm: true}` | links Google to the existing email/password account after the password check; 401 wrong password; 429 after 5 failures |
| ✅ | `POST /api/auth/google/separate` `{code, client_key}` | creates a separate Google-only account instead of linking |
| ✅ | `GET /api/me`, `PATCH /api/me` `{display_name?, email?, timezone?}` | the signed-in profile |

Every other endpoint acts only on the signed-in user's data (`Authorization: Bearer <token>`); another user's ids return 404.

## Weather and locations

| | Method & path | Notes |
|---|---|---|
| ✅ | `GET /api/locations/search?q=` | WeatherAPI search |
| ✅ | `POST /api/locations` `{weatherapi_id}` or `{query}` | resolves timezone, caches the first forecast |
| ✅ | `GET /api/locations` | |
| ✅ | `GET /api/locations/{id}/forecast?refresh=` | normalized forecast snapshot |
| ✅ | `GET /api/weather/{location_id}?refresh=` | current conditions + forecast with `issued_at`, `retrieved_at`, `stale` |
| ✅ | `GET /api/radar/{location_id}` | latest observed NOAA MRMS PrecipRate frame around the location: age, point rate, coverage, legend, overlay URL + lat/lon bounds; `available: false` + reason when outside CONUS, stale (> RADAR_MAX_AGE_MINUTES) or unreachable |
| ✅ | `GET /api/radar/{location_id}/timeline?method=optical_flow\|persistence\|steps` | observed frames (`observed: true`) then predicted frames (`observed: false`, `lead_min`) |
| ✅ | `GET /api/radar/{location_id}/motion` | optical-flow motion vectors (m/s, east/north), mean speed and direction |
| ✅ | `GET /api/radar/{location_id}/sessions` | radar rain risk for your sessions in the nowcast horizon against each activity's rain limit (`over_limit`) |
| ✅ | `GET /api/radar/{location_id}/image/{kind}/{epoch}.png` | colourized overlay (transparent < 0.1 mm/h; grey = no coverage) |
| ✅ | `GET /api/nowcast/{location_id}` | persistence + optical flow point nowcasts: intensity, neighbourhood exceedance (heuristic), arrival time, 10/50/90 % spatial quantiles, coverage, timestamps |
| ✅ | `GET /api/nowcast/{location_id}/ensemble` | pySTEPS ensemble (20 members: ensemble quantiles, member-fraction exceedance). Computed in a background thread: first call returns `computing: true`; `available: false` when pySTEPS isn't installed. Frames carry `category`: observed · deterministic · probabilistic |
| ✅ | `GET /api/alerts/{location_id}` | NWS active alerts (needs NWS_USER_AGENT); "absence of an alert does not mean safe" |

## Preferences, availability, goals

| | Method & path | Notes |
|---|---|---|
| ✅ | `GET/PUT /api/locations/{id}/preferences` | `{limits, preferred}`; limits are hard, preferred are soft |
| ✅ | `GET /api/availability` | rules + exceptions (commitments). Imported Google events appear here with `source` = `google` (or `google_busy` from freeBusy), `title`, `start_epoch`/`end_epoch`, `all_day`, `blocking`, `excluded`, `status_detail`, `recurring` |
| ✅ | `PUT /api/availability/rules` | replaces the weekly template |
| ✅ | `POST /api/availability/exceptions`, `PUT/DELETE /api/availability/exceptions/{id}` | `kind`: `available` or `blocked` |
| ✅ | `GET /api/activities` | predefined activities (run, walk, cycle, hike, tennis, workout, photography) with defaults; any other name is a custom activity |
| ✅ | `GET/POST /api/goals`, `PUT/PATCH/DELETE /api/goals/{id}` | one goal per activity. Fields: `activity` (normalized; custom names allowed), `label`, `duration_minutes`, `sessions_per_week`, `separate_days`, `min_gap_minutes` (activity-specific recovery), `prep_minutes`, `travel_minutes`, `max_sessions_per_day`, `priority` (1–3), `location_id`, `limits_override`, `preferred_override`; response adds `activity_label` |
| ✅ | `PATCH /api/availability/exceptions/{id}` `{excluded}` | include/exclude any commitment (manual or imported) from scheduling. Imported ones are read-only otherwise (PUT/DELETE → 409) |
| ✅ | `GET /api/timeline?days=&past_hours=` | **unified calendar**: commitments (manual + Google, with `blocking`/`excluded`) and sessions of accepted plans + the newest suggestion (`suggested`), sorted, local ISO + UTC epochs |
| ✅ | `GET /api/preferences/calibration?location_id=&goal_id=` | next most informative pair of real forecast windows (`comparison.a/b`, `expected_information_gain`, `focus`), or `{done, reason}`; idempotent while a question is pending |
| ✅ | `POST /api/preferences/comparison` `{comparison_id, choice: a\|b\|skip}` | updates the posterior; `skip` is never a preference |
| ✅ | `GET /api/preferences/learned?activity=` | weights (posterior mean, sd, 95 % interval) next to the manual prior, observation counts, reward function, exploration settings |
| ✅ | `GET /api/preferences/comparisons`, `DELETE /api/preferences/learned?confirm=true` | history; forget learned preferences (raw interaction logs are kept) |
| ✅ | Calendar: see the Google Calendar section below | |

## Candidates and ranking

| | Method & path | Notes |
|---|---|---|
| ✅ | `POST /api/candidates/generate` `{location_id, goal_id, limit?, include_ineligible?}` | every window with features and hard-constraint results (not saved) |
| ✅ | `POST /api/candidates/rank` | same, ordered by the active ranker, with utility breakdowns |
| ✅ | `GET /api/candidates/{id}/explain` | features, utility contributions, violations, whether it was selected |

## Plans

| | Method & path | Notes |
|---|---|---|
| ✅ | `POST /api/plans` (alias `POST /api/plans/generate`) `{location_id, goal_id, goal_ids?, refresh_weather?, profile?}` | builds a draft plan; with `goal_ids` all goals are optimized **jointly** (response `goals[]`, sessions carry `goal_id`, `activity`, `activity_label`); `profile` ∈ balanced, weather_first, convenience_first, reliability_first, stability_first. Accepting supersedes every live plan sharing a goal |
| ✅ | `GET /api/plans?status=`, `GET /api/plans/{id}?include_candidates=` | |
| ✅ | `POST /api/plans/{id}/accept` | supersedes other plans for the goal |
| ✅ | `POST /api/plans/{id}/refresh?repair_locks=` | new forecast → **proposed** version with `changes`; locked sessions kept. 409 `lock_conflict` with structured `conflicts` if locks can't all be kept |
| ✅ | `POST /api/plans/{id}/replan` `{expected_version?, idempotency_key?, trigger?, repair_locks?}` | rolling-horizon re-evaluation: `decision` (proposed \| not_worth_it), `comparison` (original vs proposed: objective, expected utility, CVaR, P(goal met), modified sessions, reasons), `safety_violations`, `conflicts`; 409 on a stale version |
| ✅ | `GET /api/plans/{id}/replanning` | replanning decisions log |
| ✅ | `GET /api/plans/{id}/risk` | ensemble risk: P(goal met), expected shortfall, VaR/CVaR, distribution of weather-OK sessions, per-session feasibility fraction and quantiles; `available: false` without an ensemble |
| ✅ | `GET /api/plans/{id}/alternatives`, `POST /api/plans/{id}/alternatives/{profile}` | five objective profiles re-solved on the plan's candidates; adopting one creates a *proposed* version |
| ✅ | `GET /api/plans/{id}/what-if?candidate_id=` | force a window, re-solve, compare feasibility, objective, goal, risk, required changes |
| ✅ | `GET /api/plans/{id}/solvers` | greedy / penalty / lexicographic / stochastic / CVaR / stability-aware on the same candidates, with the same metrics |
| ✅ | `PATCH /api/plans/{id}/sessions/{sid}` (alias `PATCH /api/sessions/{sid}`) `{candidate_id?, locked?, override?}` | user-picked times are locked. A window outside the user's own weather limits needs `override: true` (409 otherwise). Safety hazards (thunderstorm, extreme heat or cold, gale-force wind or gusts) and clashes are always 409 |
| ✅ | `POST /api/plans/{id}/sessions` `{candidate_id, override?}`, `DELETE /api/sessions/{sid}` | add / remove a session |
| ✅ | `GET /api/plans/{id}/options?session_id=&goal_id=` | every day of the 7-day horizon and every window, each with `status` (`recommended`, `ok`, `warning` = outside your limits and overridable, `blocked`, `taken` or `current`), `warnings`, `blocked_reasons`, `risk_warning`, `suitability`, plus each day's best pick and a `note` when nothing is choosable. Read-only |
| ✅ | `GET /api/plans/{id}/explain` | sessions with utility, higher-ranked windows not chosen and why, solver status/objective/bound/runtime, greedy baseline |
| ✅ | `GET /api/plans/{id}/export.ics` | RFC 5545 calendar file |

Plan sessions and candidates include `preference` (learned model: mean, sd, sampled, explored,
contributions) and `risk` (ensemble feasibility fraction, expected utility, exposure, coverage), plus `eligible`, `tentative` (no forecast yet), `violations`,
`score`, `rank`, `weather` and `utility` (`total`, `confidence`, `components[]` with exact
`contribution`s). Superseded plans return 409 on edits.

## Feedback and monitoring

| | Method & path | Notes |
|---|---|---|
| ✅ | `POST /api/feedback` `{candidate_id, rating 0–4, reason?}` | |
| ✅ | `GET /api/health` | provider configured, horizon; never returns keys |
| ✅ | `POST /api/feedback/interaction` `{session_id, kind}` | kind ∈ viewed, completed, not_completed, weather_cancelled, calendar_cancelled |
| ✅ | `POST /api/feedback/completion` `{session_id, completed, reason?: weather\|calendar\|other}` | accepted plans only; "completed" only after the start time; returns the derived reward (null = none) |
| ✅ | `POST /api/feedback/rating` `{session_id \| candidate_id, rating 0–4, reason?}` | also stored as explicit feedback |
| ✅ | `GET /api/models/active` | which ranker/optimizer/nowcast models are active for you |
| ✅ | `GET /api/metrics` (header `X-Admin-Token`) | aggregate counts and solver runtimes; 403 when ADMIN_TOKEN is unset |

## Google Calendar

| | Method & path | Notes |
|---|---|---|
| ✅ | `GET /api/calendar/connect?write=&calendar_list=&import_events=` | returns `{authorization_url}`; scope `calendar.events.freebusy`, plus `calendar.events.owned` when `write=true`, plus `calendar.events.readonly` + `calendar.calendarlist.readonly` when `import_events=true` |
| ✅ | `GET /auth/google/callback?code=&state=` | no auth header (state identifies the user); redirects to `FRONTEND_URL/?calendar=connected` or `?calendar=error&reason=` |
| ✅ | `GET /api/calendar/status` | connected, granted capabilities, last sync, app-created events; never returns tokens |
| ✅ | `POST /api/calendar/sync` (alias `/import`) `{days?, calendars?}` `?replan=` | **Sync now**: with event access, imports events into commitments (upsert by calendar+event id; recurring instances, all-day, transparency, declined; deletions removed; failed calendars keep their last snapshot); otherwise freeBusy blocks become untitled commitments. Returns counts, `conflicts` (accepted sessions now clashing) and `replans` (calendar-triggered, *proposed* only) |
| ✅ | `GET/PUT /api/calendar/calendars` | list calendars (needs calendar-list scope) / choose which to import |
| ✅ | `GET /api/calendar/conflicts` | accepted future sessions overlapping blocking commitments |
| ✅ | `GET /api/calendar/availability?days=` | busy intervals in UTC and local time |
| ✅ | `POST /api/calendar/events` `{session_id, confirm: true}` | idempotent; 400 without `confirm`, 403 without write scope |
| ✅ | `PATCH /api/calendar/events/{event_id}` `{confirm: true, session_id?}` | app-created events only |
| ✅ | `DELETE /api/calendar/events/{event_id}?confirm=true` | app-created events only |
| ✅ | `POST /api/calendar/export/preview` `{plan_id, session_ids?}` | events an export would `create`, `update` or leave `unchanged`, plus `stale` app events from older plan versions. Writes nothing |
| ✅ | `POST /api/calendar/export` `{plan_id, session_ids?, remove_event_ids?, confirm: true}` | accepted plans only; 400 without `confirm`, 403 without write scope. An event already at the same time is reused instead of duplicated, and only stale events from the preview can be removed |

Sunpocket's own events are never imported back as commitments. Event import skips them by their private property. With freeBusy, a busy block is ignored only when it is made up entirely of exported sessions, so a real meeting next to or over a session still counts.
| ✅ | `DELETE /api/calendar/connection` | revokes the token, deletes stored tokens and busy times |

## Assistant (Gemini)

All need `X-User-Id`; LLM-backed routes are rate-limited per user and return 503 when Gemini
is off or failing (429 when rate-limited).

| | Method & path | Notes |
|---|---|---|
| ✅ | `GET /api/assistant/status` | available, model |
| ✅ | `POST /api/assistant/chat` `{messages: [{role, text}]}` | function-calling loop; returns `reply`, `tool_calls`, `proposals`, `usage` |
| ✅ | `POST /api/assistant/parse-preferences` `{text}` | quote-verified fields, dropped fields, clarification questions, pending proposals |
| ✅ | `POST /api/assistant/parse-goals` `{text}` | multi-activity intent extraction (quote-verified) → `create_goal` / `update_goal` proposals to confirm |
| ✅ | `POST /api/assistant/parse-feedback` `{text, session_id?}` | stores a *proposed* observation |
| ✅ | `POST /api/assistant/explain` `{plan_id?, candidate_id?}` | Gemini text if it passes the number check, else deterministic (`source`) |
| ✅ | `POST /api/assistant/propose-change` `{request}` or `{text}` | structured requests work without Gemini |
| ✅ | `GET /api/assistant/proposals?status=`, `POST /api/assistant/proposals/{id}/confirm`, `POST /api/assistant/proposals/{id}/reject` | confirm re-validates and applies |
| ✅ | `POST /api/assistant/observations/{id}/confirm`, `…/reject` | confirmed ratings become feedback rows |
| ✅ | `GET /api/assistant/usage?days=` | calls, tokens, latency by purpose |
