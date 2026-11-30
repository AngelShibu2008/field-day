// Typed client for the Sunpocket backend (backend/main.py).
// Base URL: VITE_API_URL (see .env.example), default http://localhost:8000.

export const API_URL = (import.meta.env.VITE_API_URL as string | undefined)?.replace(/\/$/, "") ??
  "http://localhost:8000";

const TOKEN_KEY = "sunpocket.token";

// Settings saved by the app before it was renamed (fieldday.*) move to sunpocket.* once.
(() => {
  try {
    for (const key of Object.keys(localStorage)) {
      if (!key.startsWith("fieldday.")) continue;
      const next = "sunpocket." + key.slice("fieldday.".length);
      if (localStorage.getItem(next) === null) localStorage.setItem(next, localStorage.getItem(key) ?? "");
      localStorage.removeItem(key);
    }
  } catch {
    /* storage unavailable */
  }
})();

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable */
  }
}

/** Email of an account used before passwords existed (pre-fills the sign-in form). */
export function getLegacyEmail(): string | null {
  try {
    return localStorage.getItem("sunpocket.userId");
  } catch {
    return null;
  }
}

/** Fired when the server rejects the saved session (expired, or signed out everywhere). */
export const SESSION_EXPIRED_EVENT = "sunpocket:session-expired";

function authHeaders(): Record<string, string> {
  const token = getToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
    public code?: string, // machine-readable reason, when the server gives one
  ) {
    super(message);
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, {
      method,
      headers: {
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...authHeaders(),
        "X-User-Timezone": Intl.DateTimeFormat().resolvedOptions().timeZone,
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new ApiError(`Can't reach the Sunpocket server at ${API_URL}. Is the backend running?`, 0);
  }
  if (response.status === 204) return undefined as T;
  const data = await response.json().catch(() => null);
  if (response.status === 401 && getToken() && !path.startsWith("/api/auth/")) {
    setToken(null);
    window.dispatchEvent(new Event(SESSION_EXPIRED_EVENT));
  }
  if (!response.ok) {
    if (response.status === 405) {
      // The route exists but not for this method: the server is running older code.
      throw new ApiError(
        "The Sunpocket server is running an older version that can't do this yet. Restart the backend (python -m backend.dev) and try again.",
        405,
      );
    }
    const detail = data?.detail;
    const message = typeof detail === "string"
      ? detail
      : Array.isArray(detail)
        ? detail.map((d: { msg?: string }) => d.msg).join("; ")
        : typeof detail?.message === "string"
          ? detail.message
          : `Request failed (${response.status})`;
    throw new ApiError(message, response.status, typeof detail?.code === "string" ? detail.code : undefined);
  }
  return data as T;
}

// ── Types (mirror backend/schemas.py and routes/plans.py) ──────────────────

export type TimeOfDay = "morning" | "midday" | "afternoon" | "evening";

export type AuthUser = {
  id: number;
  email: string | null;
  display_name: string | null;
  timezone: string;
  google_linked?: boolean;
};
export type AuthResult = { token: string; user: AuthUser };
export type GoogleSignInResult =
  | ({ status: "signed_in" } & AuthResult)
  | { status: "link_required"; email: string | null; google_name: string | null };

// ── Sign in with Google: the tab keeps a random key so only it can finish the sign-in ──
const GOOGLE_KEY = "sunpocket.googleSignIn";

/** A new random key for this tab (sessionStorage survives the trip to Google and back). */
export function newGoogleClientKey(): string {
  const bytes = new Uint8Array(32);
  crypto.getRandomValues(bytes);
  const key = btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  try {
    sessionStorage.setItem(GOOGLE_KEY, key);
  } catch {
    /* storage unavailable: the sign-in will fail safely */
  }
  return key;
}

export function googleClientKey(): string | null {
  try {
    return sessionStorage.getItem(GOOGLE_KEY);
  } catch {
    return null;
  }
}

export function clearGoogleClientKey() {
  try {
    sessionStorage.removeItem(GOOGLE_KEY);
  } catch {
    /* ignore */
  }
}
export type User = { id: number; auth_subject: string; email: string | null; display_name: string | null; timezone: string };

export type LocationResult = {
  weatherapi_id: number;
  name: string;
  region: string;
  country: string;
  lat: number;
  lon: number;
};

export type Location = {
  id: number;
  name: string;
  region: string | null;
  country: string | null;
  lat: number;
  lon: number;
  timezone: string;
};

export type ForecastHour = {
  time_epoch: number;
  time: string; // "YYYY-MM-DD HH:MM", location-local
  temp_c: number;
  feelslike_c: number;
  chance_of_rain: number;
  chance_of_snow: number;
  wind_kph: number;
  condition_text: string;
  condition_icon: string | null;
};

export type ForecastDay = { date: string; sunrise: string; sunset: string; hours: ForecastHour[] };

export type Forecast = {
  snapshot_id: number;
  retrieved_at: string;
  location: { name: string; region: string; country: string; tz_id: string };
  days: ForecastDay[];
  provider?: "open-meteo" | "weatherapi";
  attribution?: string | null;
  fallback_reason?: string | null;
  missing_hours?: number;
  stale?: boolean;
};

export type WeatherLimits = {
  max_rain_chance: number;
  max_snow_chance: number;
  max_wind_kph: number;
  min_feelslike_c: number;
  max_feelslike_c: number;
  require_daylight: boolean;
};

export type PreferredConditions = {
  ideal_temp_min_c: number;
  ideal_temp_max_c: number;
  preferred_times: TimeOfDay[];
  temp_weight: number;
  rain_weight: number;
  wind_weight: number;
  time_weight: number;
};

export type Preferences = {
  location_id: number;
  limits: WeatherLimits;
  preferred: PreferredConditions;
};

export type AvailabilityRule = { id?: number; weekday: number; start_local: string; end_local: string };

export type AvailabilityException = {
  id: number;
  date: string;
  start_local: string;
  end_local: string;
  kind: "available" | "blocked";
  note: string | null;
  // imported from Google Calendar (read-only here; can be excluded from scheduling)
  source?: "manual" | "google" | "google_busy";
  title?: string | null;
  calendar_id?: string | null;
  start_epoch?: number | null;
  end_epoch?: number | null;
  all_day?: boolean;
  blocking?: boolean;
  excluded?: boolean;
  status_detail?: string | null;
  recurring?: boolean;
};

export type ExceptionInput = Pick<AvailabilityException, "date" | "start_local" | "end_local" | "kind" | "note">;

export type Goal = {
  id: number;
  activity: string;
  duration_minutes: number;
  sessions_per_week: number;
  separate_days: boolean;
  min_gap_minutes: number; // recovery between sessions
  prep_minutes: number; // getting ready, before travel
  travel_minutes: number; // each way
  max_sessions_per_day: number | null; // null → 1 with separate_days, else unlimited
  active: boolean;
  label?: string | null; // display name (custom activities)
  activity_label?: string;
  location_id?: number | null;
  priority?: number; // 1 low · 2 normal · 3 high
  limits_override?: Partial<WeatherLimits> | null;
  preferred_override?: Partial<PreferredConditions> | null;
};

export type GoalInput = Omit<Goal, "id" | "active" | "activity_label">;

export type ActivityInfo = {
  key: string;
  label: string;
  default_duration_minutes: number;
  default_sessions_per_week: number;
  default_recovery_minutes: number;
  default_separate_days: boolean;
};

export type PlanGoal = {
  id: number;
  activity: string;
  activity_label: string;
  label: string | null;
  duration_minutes: number;
  sessions_per_week: number;
  priority: number;
  location_id: number | null;
  min_gap_minutes: number;
  separate_days: boolean;
  max_sessions_per_day: number | null;
};

export type TimelineItem = {
  type: "commitment" | "session";
  id: string;
  title: string;
  start: string;
  end: string;
  start_epoch: number;
  end_epoch: number;
  // commitments
  commitment_id?: number;
  source?: string;
  all_day?: boolean;
  blocking?: boolean;
  excluded?: boolean;
  status_detail?: string | null;
  // sessions
  session_id?: number;
  plan_id?: number;
  plan_status?: string;
  suggested?: boolean;
  goal_id?: number;
  activity?: string;
  locked?: boolean;
  outcome?: string | null;
  tentative?: boolean;
  weather_ok_fraction?: number | null;
  condition_icon?: string | null;
  feelslike_c?: number | null;
  chance_of_rain?: number | null;
};
export type Timeline = { timezone: string; from: string; to: string; items: TimelineItem[] };

export type SyncResult = {
  mode: "events" | "freebusy";
  added?: number;
  updated?: number;
  removed?: number;
  busy_intervals?: number;
  errors: string[];
  changed: boolean;
  conflicts: { plan_id: number; session_id: number; when: string; locked: boolean; activity: string }[];
  replans: { plan_id: number; decision: string; proposed_plan_id?: number | null; reason?: string }[];
};

export type CandidateWeather = {
  condition_text: string | null;
  condition_icon: string | null;
  temp_c: number;
  feelslike_c: number;
  chance_of_rain: number;
  chance_of_snow: number;
  wind_kph: number;
};

/** Deterministic utility breakdown (backend/services/utility.py). Contributions sum to `total`. */
export type UtilityComponent = {
  name: "temperature" | "precipitation" | "wind" | "daylight" | "time_of_day";
  label: string;
  score: number; // 0..1
  weight: number;
  contribution: number;
  known: boolean; // false on tentative days (no forecast yet)
};

export type Utility = {
  version: number;
  total: number;
  confidence: number; // 1, or < 1 for tentative days
  components: UtilityComponent[];
};

export type Candidate = {
  id: number;
  start: string; // ISO with the location's offset
  end: string;
  eligible: boolean;
  provisional: boolean; // day is past the weather forecast; weather values are placeholders
  tentative: boolean; // same as provisional (spec name)
  utility: Utility | null; // null on plans created before utility scoring
  violations: string[];
  safety?: string[]; // mandatory safety hazards (never overridable)
  score: number | null;
  rank: number | null;
  goal_id?: number | null;
  weather: CandidateWeather;
  risk?: SessionRisk | null;
  preference?: PreferenceDetail | null;
};

export type SessionRisk = {
  p_feasible: number | null; // ensemble frequency, not a calibrated probability
  feasibility_fraction?: number | null;
  expected_utility?: number | null;
  expected_precip_mm?: number;
  coverage?: number;
  members?: number;
};

export type PreferenceDetail = {
  model: string;
  mean: number;
  sd: number;
  sampled: number | null;
  explored: boolean;
  contributions: { name: string; label: string; value: number; weight: number; contribution: number }[];
};

export type PlanSession = Candidate & {
  id: number; // session id
  candidate_id: number;
  locked: boolean;
  overridden?: string[]; // limits the user chose to override for this session
  outcome?: string | null;
  goal_id?: number;
  activity?: string;
  activity_label?: string;
  explanation: string | null;
  alternatives: Candidate[];
};

export type SlotStatus = "recommended" | "ok" | "warning" | "blocked" | "taken" | "current";

export type OptionSlot = Candidate & {
  status: SlotStatus;
  selectable: boolean;
  needs_override: boolean;
  warnings: string[]; // own weather limits this window breaks (overridable)
  blocked_reasons: string[]; // safety or scheduling reasons it can't be chosen
  risk_warning: string | null;
  suitability: number | null; // utility 0–1
  activity_label: string | null;
};

export type OptionDay = {
  date: string;
  slots: OptionSlot[];
  best_candidate_id: number | null;
  best_status: SlotStatus | null;
  recommended_ids: number[];
  note: string | null;
};

export type PlanOptions = { plan_id: number; session_id: number | null; timezone: string; days: OptionDay[] };

export type ExportEvent = {
  session_id: number;
  action: "create" | "update" | "unchanged";
  event_id: string | null;
  summary: string;
  description: string;
  start_local: string;
  end_local: string;
};

export type ExportPreview = {
  plan_id: number;
  plan_status: Plan["status"];
  configured: boolean;
  connected: boolean;
  can_write: boolean;
  events: ExportEvent[];
  stale: { event_id: string; start_local: string; end_local: string; reason: string }[];
  summary: { create: number; update: number; unchanged: number };
  applied?: { created: number; updated: number; unchanged: number; removed: number };
};

export type PlanChange = {
  type: "unchanged" | "moved" | "removed" | "added";
  session_id?: number;
  before?: { start: string; end: string };
  after?: { start: string; end: string };
  reason?: string;
};

export type Plan = {
  id: number;
  status: "draft" | "proposed" | "accepted" | "superseded";
  version: number;
  parent_plan_id: number | null;
  location: { id: number; name: string; timezone: string };
  goal: {
    id: number;
    activity: string;
    duration_minutes: number;
    sessions_per_week: number;
    separate_days: boolean;
    min_gap_minutes: number;
  };
  goals?: PlanGoal[];
  range: { start: string; end: string };
  ranker: { name: string; model_version_id: number | null };
  profile?: string;
  risk_available?: boolean;
  notes: string | null;
  changes: PlanChange[] | null;
  created_at: string;
  forecast_retrieved_at: string;
  sessions: PlanSession[];
  stats: { candidates: number; eligible: number };
  forecast?: ForecastDay[];
  candidates?: Candidate[]; // every window considered, with ?include_candidates=true
};

export type CalendarStatus = {
  configured: boolean; // server has GOOGLE_CLIENT_ID / SECRET
  connected: boolean;
  status: "connected" | "reauth_required" | null;
  can_read_availability: boolean;
  can_write_events: boolean;
  can_import_events?: boolean;
  can_list_calendars?: boolean;
  last_import_at?: string | null;
  import_summary?: { added: number; updated: number; removed: number; calendars: string[]; errors: string[]; at: string } | null;
  selected_calendars: string[];
  last_sync_at: string | null;
  last_error: string | null;
  app_events: { event_id: string; session_id: number; plan_id: number; status: string }[];
};

export type Proposal = {
  id: number;
  kind: "move_session" | "add_session" | "remove_session" | "update_preferences" | "update_goal";
  summary: string;
  status: "pending" | "applied" | "rejected" | "expired" | "failed";
  payload: Record<string, unknown>;
  result: Record<string, unknown> | null;
  requires_confirmation: boolean;
};

export type ChatMessage = { role: "user" | "model"; text: string };

export type ChatReply = {
  reply: string;
  tool_calls: { tool: string; args: Record<string, unknown>; ok: boolean; error: string | null }[];
  proposals: Proposal[];
  model: string;
};

// ── Radar, nowcasts, alerts (Phase 2) ──────────────────────────────────────

export type Bounds = [[number, number], [number, number]];
export type RadarFrameMeta = {
  kind: string;
  observed: boolean;
  category?: "observed" | "deterministic" | "probabilistic";
  category_label?: string;
  valid_epoch: number;
  valid_time: string;
  lead_min: number | null;
  image_url: string;
  coverage: number;
  max_mmh: number | null;
  bounds: Bounds;
};
export type LegendStop = { min_mmh?: number; no_coverage?: boolean; color: string };
export type Unavailable = { available: false; reason: string };
export type RadarTimeline =
  | Unavailable
  | {
      available: true;
      attribution: string;
      legend: LegendStop[];
      observed: RadarFrameMeta[];
      predicted: RadarFrameMeta[];
      method: string;
      predicted_note: string | null;
      center: { lat: number; lon: number };
    };
export type RadarMotion =
  | Unavailable
  | {
      available: true;
      mean_speed_ms: number;
      mean_direction_deg: number | null;
      vectors: { lat: number; lon: number; u_ms: number; v_ms: number }[];
      note: string;
    };
export type NowcastLead = {
  lead_min: number;
  valid_epoch: number;
  mean_mmh: number | null;
  neighbourhood_max_mmh?: number | null;
  quantiles_mmh: number[] | null;
  exceedance: number | null;
  exceedance_kind: string;
  coverage: number;
};
export type NowcastMethod = {
  method: string;
  arrival_min: number | null;
  horizon_min: number;
  step_min: number;
  members: number;
  series: NowcastLead[];
  available?: false;
  reason?: string;
};
export type PointNowcast =
  | Unavailable
  | {
      available: true;
      observation_epoch: number;
      observed_point_mmh: number | null;
      observed_coverage: number;
      threshold_mmh: number;
      data_age_minutes: number;
      methods: Record<string, NowcastMethod>;
      attribution: string;
    };
export type RadarSessions = {
  available: boolean;
  reason?: string;
  note?: string;
  sessions?: {
    session_id: number;
    suggested: boolean;
    activity_label: string;
    start: string;
    radar_p_rain: number | null;
    radar_max_mmh: number | null;
    radar_missing: boolean;
    rain_limit_pct: number;
    over_limit: boolean;
  }[];
};
export type Alerts = {
  available: boolean;
  reason?: string;
  note?: string;
  alerts?: { event: string; severity: string; headline: string | null; onset?: string | null; ends?: string | null; expires?: string | null }[];
};

// ── Preferences (Phase 4) ──────────────────────────────────────────────────

export type ComparisonWindow = {
  start: string;
  end: string;
  tentative: boolean;
  condition_text: string | null;
  condition_icon: string | null;
  temp_c: number | null;
  feelslike_c: number | null;
  chance_of_rain: number | null;
  chance_of_snow: number | null;
  wind_kph: number | null;
};
export type Comparison = {
  id: number;
  source: string;
  choice: "a" | "b" | "skip" | null;
  a: ComparisonWindow;
  b: ComparisonWindow;
  focus: string | null;
  focus_label: string | null;
  expected_information_gain: number | null;
  predicted_p_a: number | null;
};
export type Calibration = {
  done: boolean;
  reason?: string;
  comparison?: Comparison;
  progress: { answered: number; skipped: number; max: number };
};
export type LearnedFeature = {
  name: string;
  label: string;
  group: "weather" | "time";
  prior_weight: number;
  weight: number;
  sd: number;
  ci95: [number, number];
  change: number;
};
export type Learned = {
  activity: string;
  model: string;
  ranker_active: boolean;
  ranker: string;
  observations: { comparisons: number; rewards: number; total: number; needed: number };
  calibration: { answered: number; skipped: number; max: number };
  interactions: Record<string, number>;
  impressions: number;
  features: LearnedFeature[];
  exploration: { scale: number; safe_margin: number };
};

// ── Risk, alternatives, explanations (Phase 3) ─────────────────────────────

export type PlanRisk =
  | (Unavailable & { method: "unavailable" })
  | {
      available: true;
      method: string;
      alpha: number;
      members: number;
      model: string;
      attribution: string;
      expected_shortfall: number;
      var: number;
      cvar: number;
      p_goal_met: number;
      expected_sessions_ok: number;
      sessions_ok_distribution: { sessions: number; members: number; probability: number }[];
      sessions: {
        session_id: number;
        when: string;
        start: string;
        tentative: boolean;
        p_feasible: number | null;
        coverage: number;
        feelslike_c_q10_50_90?: number[] | null;
        precip_mm_per_h_q10_50_90?: number[] | null;
        p_wet?: number | null;
      }[];
      target: number;
      scheduled: number;
      retrieved_at?: string;
    };
export type RiskSummary = { available?: boolean; p_goal_met?: number | null; expected_shortfall?: number | null; cvar?: number | null; expected_sessions_ok?: number | null };
export type Alternative = {
  profile: string;
  label: string;
  description: string;
  feasible: boolean;
  scheduled: number;
  shortfall: number;
  total_utility: number;
  changes: number;
  risk: RiskSummary;
  sessions: { candidate_id: number; when: string; start: string; end: string; tentative: boolean; kept: boolean }[];
};
export type Alternatives = { plan_id: number; current_profile: string; risk_available: boolean; alternatives: Alternative[]; note: string | null };
export type WhatIf = {
  candidate_id: number;
  when: string;
  feasible: boolean;
  reason?: string;
  objective_difference?: number | null;
  goal?: { baseline_scheduled: number; with_this_time: number; target: number };
  weather_risk?: { baseline: RiskSummary; with_this_time: RiskSummary };
  required_changes?: { removed: { when: string }[]; added: { when: string }[] };
};
export type SolverRow = {
  solver: string;
  label: string;
  available: boolean;
  reason?: string;
  status?: string;
  scheduled?: number;
  violations?: number;
  utility?: number;
  expected_utility?: number | null;
  expected_feasible_sessions?: number | null;
  cvar?: number | null;
  p_goal_met?: number | null;
  runtime_ms?: number;
  lexicographic_optimal?: boolean | null;
};
export type PlanExplain = {
  plan_id: number;
  sessions: { session_id: number; when: string; rank: number | null; score: number | null; utility: Utility | null; explanation: string | null; locked: boolean; tentative: boolean }[];
  higher_ranked_not_selected: { candidate_id: number; when: string; rank: number; score: number; reason: string }[];
  ineligible_examples: { candidate_id: number; when: string; violations: string[] }[];
  optimization: null | {
    solver: string;
    status: string;
    objective: number | null;
    best_bound: number | null;
    runtime_ms: number;
    selected: number;
    target: number;
    shortfall: number;
    greedy_baseline: { objective: number | null; selected: number };
    details: Record<string, unknown> & { stages?: { stage: string; status: string; runtime_ms: number }[]; lexicographic_optimal?: boolean | null; risk_model?: string };
  };
  notes: string | null;
};
export type ReplanResult = {
  decision: "proposed" | "not_worth_it";
  proposed_plan_id: number | null;
  improvement: number | null;
  threshold: number;
  reason: string;
  safety_violations: { session_id: number; when: string; violations: string[] }[];
  conflicts: { session_id: number; when: string; violations: string[] }[];
  comparison?: {
    objective_difference: number;
    expected_utility_difference: number;
    cvar_difference: number | null;
    weather_risk_difference: { p_goal_met: number; expected_feasible_sessions: number } | null;
    modified_sessions: number;
    reasons: string[];
  };
  plan?: Plan;
};

/** Fetch an authenticated image (radar overlay) and return an object URL. */
async function authImage(path: string): Promise<string> {
  const response = await fetch(`${API_URL}${path}`, { headers: authHeaders() });
  if (!response.ok) throw new ApiError(`Image unavailable (${response.status})`, response.status);
  return URL.createObjectURL(await response.blob());
}

// ── Endpoints ──────────────────────────────────────────────────────────────

export const api = {
  health: () => request<{ ok: boolean; weather_configured: boolean; gemini_configured: boolean }>("GET", "/api/health"),

  me: () => request<User>("GET", "/api/me"),
  register: (email: string, password: string, name?: string) =>
    request<{ token: string; user: AuthUser }>("POST", "/api/auth/register", {
      email,
      password,
      name,
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    }),
  login: (email: string, password: string) =>
    request<{ token: string; user: AuthUser }>("POST", "/api/auth/login", { email, password }),
  logoutAll: () => request<{ signed_out: boolean }>("POST", "/api/auth/logout-all"),
  googleConfig: () => request<{ enabled: boolean; start_url: string }>("GET", "/api/auth/google/config"),
  googleComplete: (code: string, client_key: string) =>
    request<GoogleSignInResult>("POST", "/api/auth/google/complete", { code, client_key }),
  googleLink: (code: string, client_key: string, password: string) =>
    request<AuthResult>("POST", "/api/auth/google/link", { code, client_key, password, confirm: true }),
  googleSeparate: (code: string, client_key: string) =>
    request<AuthResult>("POST", "/api/auth/google/separate", { code, client_key }),
  updateMe: (patch: Partial<Pick<User, "email" | "display_name" | "timezone">>) => request<User>("PATCH", "/api/me", patch),

  searchLocations: (q: string) =>
    request<LocationResult[]>("GET", `/api/locations/search?q=${encodeURIComponent(q)}`),
  createLocation: (weatherapi_id: number) => request<Location>("POST", "/api/locations", { weatherapi_id }),
  locations: () => request<Location[]>("GET", "/api/locations"),
  forecast: (locationId: number, refresh = false) =>
    request<Forecast>("GET", `/api/locations/${locationId}/forecast${refresh ? "?refresh=true" : ""}`),

  preferences: (locationId: number) => request<Preferences>("GET", `/api/locations/${locationId}/preferences`),
  savePreferences: (locationId: number, body: Pick<Preferences, "limits" | "preferred">) =>
    request<Preferences>("PUT", `/api/locations/${locationId}/preferences`, body),

  availability: () =>
    request<{ rules: AvailabilityRule[]; exceptions: AvailabilityException[] }>("GET", "/api/availability"),
  replaceRules: (rules: AvailabilityRule[]) => request<AvailabilityRule[]>("PUT", "/api/availability/rules", rules),
  addException: (body: ExceptionInput) =>
    request<AvailabilityException>("POST", "/api/availability/exceptions", body),
  updateException: (id: number, body: ExceptionInput) =>
    request<AvailabilityException>("PUT", `/api/availability/exceptions/${id}`, body),
  deleteException: (id: number) => request<void>("DELETE", `/api/availability/exceptions/${id}`),

  goals: () => request<Goal[]>("GET", "/api/goals"),
  createGoal: (body: GoalInput) => request<Goal>("POST", "/api/goals", body),
  updateGoal: (id: number, body: GoalInput) => request<Goal>("PUT", `/api/goals/${id}`, body),

  generatePlan: (location_id: number, goal_id: number, goal_ids?: number[]) =>
    request<Plan>("POST", "/api/plans/generate", { location_id, goal_id, goal_ids }),
  activities: () => request<ActivityInfo[]>("GET", "/api/activities"),
  patchGoal: (id: number, patch: Partial<GoalInput>) => request<Goal>("PATCH", `/api/goals/${id}`, patch),
  archiveGoal: (id: number) => request<void>("DELETE", `/api/goals/${id}`),
  setExcluded: (id: number, excluded: boolean) =>
    request<AvailabilityException>("PATCH", `/api/availability/exceptions/${id}`, { excluded }),
  timeline: (days = 7) => request<Timeline>("GET", `/api/timeline?days=${days}`),
  plans: (status?: Plan["status"]) =>
    request<Plan[]>("GET", `/api/plans${status ? `?status=${status}` : ""}`),
  plan: (id: number, includeCandidates = false) =>
    request<Plan>("GET", `/api/plans/${id}${includeCandidates ? "?include_candidates=true" : ""}`),
  acceptPlan: (id: number) => request<Plan>("POST", `/api/plans/${id}/accept`),
  refreshPlan: (id: number) => request<Plan>("POST", `/api/plans/${id}/refresh`),
  updateSession: (id: number, patch: { candidate_id?: number; locked?: boolean; override?: boolean }) =>
    request<Plan>("PATCH", `/api/sessions/${id}`, patch),
  addSession: (planId: number, candidate_id: number, override = false) =>
    request<Plan>("POST", `/api/plans/${planId}/sessions`, { candidate_id, override }),
  planOptions: (planId: number, sessionId?: number) =>
    request<PlanOptions>("GET", `/api/plans/${planId}/options${sessionId !== undefined ? `?session_id=${sessionId}` : ""}`),
  deleteSession: (id: number) => request<Plan>("DELETE", `/api/sessions/${id}`),
  /** iCalendar text for a plan; the caller turns it into a download. */
  exportIcs: async (planId: number) => {
    let response: Response;
    try {
      response = await fetch(`${API_URL}/api/plans/${planId}/export.ics`, { headers: authHeaders() });
    } catch {
      throw new ApiError(`Can't reach the Sunpocket server at ${API_URL}. Is the backend running?`, 0);
    }
    if (!response.ok) throw new ApiError(`Calendar export failed (${response.status})`, response.status);
    return response.blob();
  },

  calendarStatus: () => request<CalendarStatus>("GET", "/api/calendar/status"),
  calendarConnect: (write = false, importEvents = false) =>
    request<{ authorization_url: string }>("GET", `/api/calendar/connect?write=${write}&import_events=${importEvents}`),
  calendarSync: (days = 8) => request<SyncResult>("POST", "/api/calendar/sync", { days }),
  calendars: () => request<{ id: string; summary: string; primary: boolean; selected: boolean }[]>("GET", "/api/calendar/calendars"),
  selectCalendars: (calendars: string[]) => request<{ selected_calendars: string[] }>("PUT", "/api/calendar/calendars", { calendars }),
  calendarDisconnect: () => request<void>("DELETE", "/api/calendar/connection"),
  calendarExportPreview: (plan_id: number, session_ids?: number[]) =>
    request<ExportPreview>("POST", "/api/calendar/export/preview", { plan_id, session_ids }),
  calendarExport: (plan_id: number, session_ids: number[], remove_event_ids: string[]) =>
    request<ExportPreview>("POST", "/api/calendar/export", { plan_id, session_ids, remove_event_ids, confirm: true }),
  calendarAddEvent: (session_id: number) =>
    request<{ event_id: string; created: boolean }>("POST", "/api/calendar/events", { session_id, confirm: true }),

  assistantStatus: () => request<{ available: boolean; model: string | null }>("GET", "/api/assistant/status"),
  assistantChat: (messages: ChatMessage[]) => request<ChatReply>("POST", "/api/assistant/chat", { messages }),
  confirmProposal: (id: number) => request<Proposal>("POST", `/api/assistant/proposals/${id}/confirm`),
  rejectProposal: (id: number) => request<Proposal>("POST", `/api/assistant/proposals/${id}/reject`),

  feedback: (candidate_id: number, rating: number, reason?: string) =>
    request<{ id: number }>("POST", "/api/feedback", { candidate_id, rating, reason }),
  completion: (session_id: number, completed: boolean, reason?: "weather" | "calendar" | "other") =>
    request<{ kind: string; reward: number | null }>("POST", "/api/feedback/completion", { session_id, completed, reason }),

  radarTimeline: (locationId: number, method = "optical_flow") =>
    request<RadarTimeline>("GET", `/api/radar/${locationId}/timeline?method=${method}`),
  radarMotion: (locationId: number) => request<RadarMotion>("GET", `/api/radar/${locationId}/motion`),
  radarSessions: (locationId: number) => request<RadarSessions>("GET", `/api/radar/${locationId}/sessions`),
  radarImage: authImage,
  nowcast: (locationId: number) => request<PointNowcast>("GET", `/api/nowcast/${locationId}`),
  nowcastEnsemble: (locationId: number) => request<PointNowcast>("GET", `/api/nowcast/${locationId}/ensemble`),
  alerts: (locationId: number) => request<Alerts>("GET", `/api/alerts/${locationId}`),

  calibration: (locationId: number, goalId: number) =>
    request<Calibration>("GET", `/api/preferences/calibration?location_id=${locationId}&goal_id=${goalId}`),
  answerComparison: (comparison_id: number, choice: "a" | "b" | "skip") =>
    request<{ comparison: Comparison; learned: Learned }>("POST", "/api/preferences/comparison", { comparison_id, choice }),
  learned: (activity = "run", locationId?: number) =>
    request<Learned>("GET", `/api/preferences/learned?activity=${activity}${locationId ? `&location_id=${locationId}` : ""}`),
  resetLearned: (activity = "run") => request<{ reset: boolean }>("DELETE", `/api/preferences/learned?activity=${activity}&confirm=true`),

  planRisk: (id: number) => request<PlanRisk>("GET", `/api/plans/${id}/risk`),
  planAlternatives: (id: number) => request<Alternatives>("GET", `/api/plans/${id}/alternatives`),
  adoptAlternative: (id: number, profile: string) => request<Plan>("POST", `/api/plans/${id}/alternatives/${profile}`),
  whatIf: (id: number, candidateId: number) => request<WhatIf>("GET", `/api/plans/${id}/what-if?candidate_id=${candidateId}`),
  planSolvers: (id: number) => request<{ solvers: SolverRow[]; label: string }>("GET", `/api/plans/${id}/solvers`),
  planExplain: (id: number) => request<PlanExplain>("GET", `/api/plans/${id}/explain`),
  replan: (id: number, expected_version: number) =>
    request<ReplanResult>("POST", `/api/plans/${id}/replan`, { expected_version, trigger: "manual" }),
};
