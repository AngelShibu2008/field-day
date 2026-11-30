import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ActivityInfo,
  api,
  ApiError,
  AuthResult,
  AvailabilityException,
  AvailabilityRule,
  CalendarStatus,
  Candidate,
  clearGoogleClientKey,
  ChatMessage,
  ChatReply,
  ExceptionInput,
  Forecast,
  ForecastHour,
  getLegacyEmail,
  getToken,
  Goal,
  googleClientKey,
  GoalInput,
  Location,
  LocationResult,
  newGoogleClientKey,
  Plan,
  PlanSession,
  PreferredConditions,
  Proposal,
  SESSION_EXPIRED_EVENT,
  setToken,
  SyncResult,
  TimeOfDay,
  Utility,
  WeatherLimits,
} from "./api";
import { CompletionPrompt, InsightsScreen, RadarScreen, type InsightsTab } from "./Insights";
import { CalendarImportPanel, GoalsEditor, ImportedCommitmentCard, PrivacySettings, TodayTimeline } from "./PlanExtras";
import { GoogleExportPanel, SchedulePicker } from "./Scheduling";

const A = "/assets/";
const RUN_ICON = "a147f.svg";
const COMMITMENT_ICON = "bbcd9.svg";

type Screen = "signin" | "signup" | "today" | "plan" | "review" | "weather" | "you" | "assistant" | "radar" | "insights";
type Unit = "C" | "F";
type Prefs = { limits: WeatherLimits; preferred: PreferredConditions };
type SignInHandler = (email: string, password: string, name?: string, isNew?: boolean) => void;

/** Sign in with Google, as the sign-in and sign-up screens see it. */
type GoogleAuth = { enabled: boolean | null; opening: boolean; start: () => void };
/** A Google sign-in that matched an existing email/password account and needs confirmation. */
type GoogleLinkRequest = { code: string; clientKey: string; email: string | null; googleName: string | null };

const GOOGLE_ERRORS: Record<string, string> = {
  cancelled: "Google sign-in was cancelled.",
  expired: "That Google sign-in expired or was already used. Please try again.",
  browser_mismatch: "Google sign-in has to finish in the same browser it started in. Please try again.",
  invalid_token: "Google’s response couldn’t be verified, so you weren’t signed in. Please try again.",
  token_exchange: "Google didn’t complete the sign-in. Please try again.",
  google_unavailable: "Google couldn’t be reached. Please try again in a moment.",
  google_error: "Google didn’t complete the sign-in. Please try again.",
  linked_elsewhere:
    "The Sunpocket account for this email is linked to a different Google account. Sign in with your email and password, or with that Google account.",
  link_unavailable:
    "An account with this email already exists, but it has no password to confirm it’s yours. Sign in the way you usually do.",
  not_configured: "Google sign-in isn’t set up on this server yet. Use your email and password.",
  invalid_request: "Google sign-in couldn’t start. Please try again.",
};
type Go = (screen: Screen) => void;

// ── Small storage helpers (per-browser conveniences only) ──────────────────

function readLocal(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}
function writeLocal(key: string, value: string | null) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    /* ignore */
  }
}

// ── Date / time / unit helpers ─────────────────────────────────────────────
// Backend times are ISO strings carrying the location's offset, e.g. 2026-11-14T16:00:00-08:00.
// Read the wall-clock parts straight from the string so they show in the location's time zone.

function clock(hour: number, minute: number, withSuffix = true) {
  const suffix = hour >= 12 ? "PM" : "AM";
  const h = hour % 12 || 12;
  const m = minute ? `:${minute.toString().padStart(2, "0")}` : withSuffix ? "" : ":00";
  return withSuffix ? `${h}${m} ${suffix}` : `${h}${m}`;
}

function isoClock(iso: string) {
  return { hour: Number(iso.slice(11, 13)), minute: Number(iso.slice(14, 16)) };
}

function timeRange(startIso: string, endIso: string) {
  const s = isoClock(startIso);
  const e = isoClock(endIso);
  const fmt = (t: { hour: number; minute: number }) =>
    `${t.hour % 12 || 12}:${t.minute.toString().padStart(2, "0")}`;
  const sameHalf = s.hour >= 12 === e.hour >= 12;
  return sameHalf
    ? `${fmt(s)}–${fmt(e)} ${e.hour >= 12 ? "PM" : "AM"}`
    : `${fmt(s)} ${s.hour >= 12 ? "PM" : "AM"}–${fmt(e)} ${e.hour >= 12 ? "PM" : "AM"}`;
}

function todayIn(timeZone?: string) {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
}

function addDays(date: string, days: number) {
  const [y, m, d] = date.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
}

function formatDate(date: string, options: Intl.DateTimeFormatOptions) {
  const [y, m, d] = date.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString("en-US", { timeZone: "UTC", ...options });
}

function dayLabel(date: string, today: string) {
  if (date === today) return "Today";
  if (date === addDays(today, 1)) return "Tomorrow";
  return formatDate(date, { weekday: "short", month: "short", day: "numeric" });
}

function longDate(date: string) {
  return formatDate(date, { weekday: "long", month: "long", day: "numeric" }).toUpperCase();
}

function temp(celsius: number, unit: Unit) {
  return `${Math.round(unit === "C" ? celsius : (celsius * 9) / 5 + 32)}°`;
}

function rangeLabel(min: number, max: number, unit: Unit) {
  return unit === "C"
    ? `${min}–${max}°C`
    : `${Math.round((min * 9) / 5 + 32)}–${Math.round((max * 9) / 5 + 32)}°F`;
}

function hourLabel(hour: ForecastHour) {
  return clock(Number(hour.time.slice(11, 13)), 0);
}

function allHours(forecast: Forecast | null) {
  return forecast ? forecast.days.flatMap((day) => day.hours) : [];
}

/** Hours from the current hour onward. */
function upcomingHours(forecast: Forecast | null) {
  const now = Date.now() / 1000;
  return allHours(forecast).filter((h) => h.time_epoch + 3600 > now);
}

function outlook(hours: ForecastHour[]) {
  const next = hours.slice(0, 12);
  if (!next.length) return "Forecast unavailable.";
  const wet = next.filter((h) => h.chance_of_rain >= 50 || h.chance_of_snow >= 50);
  if (!wet.length) return `${next[0].condition_text}. Mostly dry for the next 12 hours.`;
  const firstIndex = next.indexOf(wet[0]);
  const lastIndex = next.indexOf(wet[wet.length - 1]);
  if (firstIndex === 0) {
    const clears = next[lastIndex + 1];
    return clears ? `Rain likely until about ${hourLabel(clears)}.` : "Rain likely for the next 12 hours.";
  }
  return `${next[0].condition_text} now. Rain likely from about ${hourLabel(wet[0])}.`;
}

/** Runs that haven't finished yet. */
function upcomingSessions(plan: Plan | null) {
  const now = Date.now();
  return (plan?.sessions ?? [])
    .filter((session) => Date.parse(session.end) > now)
    .sort((a, b) => a.start.localeCompare(b.start));
}

function minutesBetween(startIso: string, endIso: string) {
  return Math.round((Date.parse(endIso) - Date.parse(startIso)) / 60000);
}

function hhmm(value: string) {
  const [h, m] = value.split(":").map(Number);
  return { hour: h, minute: m };
}

// Planning hours ↔ weekly availability rules
const PLANNING_HOURS: Record<string, [string, string]> = {
  "6 AM–8 PM": ["06:00", "20:00"],
  "7 AM–7 PM": ["07:00", "19:00"],
  "8 AM–6 PM": ["08:00", "18:00"],
  "9 AM–5 PM": ["09:00", "17:00"],
};

function rulesFor(hours: string): AvailabilityRule[] {
  const [start_local, end_local] = PLANNING_HOURS[hours] ?? PLANNING_HOURS["7 AM–7 PM"];
  return Array.from({ length: 7 }, (_, weekday) => ({ weekday, start_local, end_local }));
}

function hoursFromRules(rules: AvailabilityRule[]) {
  if (rules.length !== 7) return rules.length ? "Custom" : "7 AM–7 PM";
  const [first] = rules;
  if (!rules.every((r) => r.start_local === first.start_local && r.end_local === first.end_local))
    return "Custom";
  const match = Object.entries(PLANNING_HOURS).find(
    ([, [s, e]]) => s === first.start_local && e === first.end_local,
  );
  return match ? match[0] : "Custom";
}

const COMFORT_RANGES: [number, number][] = [
  [5, 15],
  [10, 20],
  [15, 24],
  [18, 27],
];

const DEFAULT_GOAL: GoalInput = {
  activity: "run",
  duration_minutes: 30,
  sessions_per_week: 3,
  separate_days: true,
  min_gap_minutes: 0,
  prep_minutes: 0,
  travel_minutes: 0,
  max_sessions_per_day: null,
};

// ── Shared UI ──────────────────────────────────────────────────────────────

function Icon({ src, size = 20, alt = "" }: { src: string; size?: number; alt?: string }) {
  return <img className="icon" src={`${A}${src}`} width={size} height={size} alt={alt} />;
}

function TrashIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true">
      <path
        d="M3 4.5h12M7.5 2.25h3M4.5 4.5l.6 9.6a1.5 1.5 0 0 0 1.5 1.4h4.8a1.5 1.5 0 0 0 1.5-1.4l.6-9.6M7.5 7.5v4.5M10.5 7.5v4.5"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function WeatherIcon({ src, size = 24, alt = "" }: { src: string | null; size?: number; alt?: string }) {
  const [failed, setFailed] = useState<string | null>(null);
  // Missing or unloadable condition icon (e.g. the icon CDN is blocked): the app's own cloud.
  if (!src || failed === src) return <Icon src="0fe59.svg" size={size} alt={alt} />;
  return <img className="icon" src={src} width={size} height={size} alt={alt} onError={() => setFailed(src)} />;
}

function Brand() {
  return (
    <div className="brand">
      <Icon src="sunpocket-logo.svg" size={25} alt="" />
      <span>sunpocket</span>
    </div>
  );
}

function PrimaryButton({
  children,
  icon,
  onClick,
  type = "button",
  disabled,
}: {
  children: React.ReactNode;
  icon?: string;
  onClick?: () => void;
  type?: "button" | "submit";
  disabled?: boolean;
}) {
  return (
    <button type={type} className="primary-button" onClick={onClick} disabled={disabled}>
      {icon && <Icon src={icon} size={17} />}
      {children}
    </button>
  );
}

function Toggle({
  checked,
  onChange,
  label,
}: {
  checked: boolean;
  onChange: (value: boolean) => void;
  label: string;
}) {
  return (
    <button
      type="button"
      className={`toggle ${checked ? "on" : ""}`}
      onClick={() => onChange(!checked)}
      aria-pressed={checked}
      aria-label={label}
    >
      <span />
    </button>
  );
}

function TopContext({
  title,
  onBack,
  action,
}: {
  title: string;
  onBack: () => void;
  action?: React.ReactNode;
}) {
  return (
    <div className="top-context">
      <button className="icon-button" onClick={onBack} aria-label="Go back">
        <Icon src="55dca.svg" />
      </button>
      <span>{title}</span>
      <div className="context-action">{action}</div>
    </div>
  );
}

const navItems: { id: Screen; label: string; activeIcon?: string; icon?: string; glyph?: React.ReactNode }[] = [
  { id: "today", label: "Today", activeIcon: "e3fc5.svg", icon: "d5b1d.svg" },
  { id: "plan", label: "Plan", activeIcon: "25a0c.svg", icon: "981e7.svg" },
  { id: "radar", label: "Radar", activeIcon: "2be1d.svg", icon: "2be1d.svg" },
  {
    id: "insights",
    label: "Insights",
    glyph: (
      <svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
        <path d="M3 16.5h14M5.5 13.5v-4M10 13.5V5M14.5 13.5V8" strokeLinecap="round" />
      </svg>
    ),
  },
  { id: "you", label: "You", activeIcon: "01aad.svg", icon: "4c690.svg" },
];

function BottomNav({ screen, go }: { screen: Screen; go: Go }) {
  const active = screen === "review" ? "plan" : screen === "weather" ? "radar" : screen;
  return (
    <nav className="bottom-nav" aria-label="Main navigation">
      {navItems.map((item) => (
        <button
          key={item.id}
          className={active === item.id ? "active" : ""}
          onClick={() => go(item.id)}
          aria-current={active === item.id ? "page" : undefined}
        >
          <span className="nav-icon">
            {item.glyph ?? <Icon src={(active === item.id ? item.activeIcon : item.icon) ?? ""} />}
          </span>
          {item.label}
        </button>
      ))}
    </nav>
  );
}

function StatusBanner({
  busy,
  error,
  onDismiss,
}: {
  busy: string | null;
  error: string | null;
  onDismiss: () => void;
}) {
  if (!busy && !error) return null;
  return (
    <div className={`status-banner ${error ? "error" : ""}`} role={error ? "alert" : "status"}>
      <span>{error ?? busy}</span>
      {error && (
        <button onClick={onDismiss} aria-label="Dismiss">
          ×
        </button>
      )}
    </div>
  );
}

// ── Location search (user flow step 1) ─────────────────────────────────────

function LocationSearch({
  onPick,
  placeholder = "Search for a city",
}: {
  onPick: (result: LocationResult) => void;
  placeholder?: string;
}) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<LocationResult[]>([]);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    const q = query.trim();
    if (q.length < 2) {
      setResults([]);
      setMessage(null);
      return;
    }
    let cancelled = false;
    const timer = window.setTimeout(() => {
      api
        .searchLocations(q)
        .then((found) => {
          if (cancelled) return;
          setResults(found);
          setMessage(found.length ? null : "No matching places");
        })
        .catch((err: unknown) => !cancelled && setMessage(err instanceof Error ? err.message : "Search failed"));
    }, 300);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [query]);

  return (
    <div className="location-search">
      <input
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder={placeholder}
        aria-label="Search for a location"
      />
      {(results.length > 0 || message) && (
        <div className="search-results">
          {message && <small>{message}</small>}
          {results.map((r) => (
            <button
              key={r.weatherapi_id}
              onClick={() => {
                onPick(r);
                setQuery("");
                setResults([]);
              }}
            >
              <strong>{r.name}</strong>
              <span>{[r.region, r.country].filter(Boolean).join(", ")}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// ── Auth ───────────────────────────────────────────────────────────────────

function AuthHeader() {
  return (
    <div className="auth-header">
      <Brand />
      <button className="text-button" onClick={() => window.alert("Sunpocket help is on the way.")}>
        Help
      </button>
    </div>
  );
}

function PasswordInput({
  placeholder,
  name = "password",
  pattern,
  title,
}: {
  placeholder: string;
  name?: string;
  pattern?: string;
  title?: string;
}) {
  const [visible, setVisible] = useState(false);
  const creating = pattern !== undefined;
  return (
    <div className="password-wrap">
      <input
        type={visible ? "text" : "password"}
        placeholder={placeholder}
        name={name}
        required
        minLength={creating ? 8 : undefined}
        pattern={pattern}
        title={title}
        autoComplete={creating ? "new-password" : "current-password"}
      />
      <button
        type="button"
        onClick={() => setVisible(!visible)}
        aria-label={visible ? "Hide password" : "Show password"}
      >
        <Icon src="e9bec.svg" size={18} />
      </button>
    </div>
  );
}

function AuthDivider({ children }: { children: React.ReactNode }) {
  return (
    <div className="auth-divider">
      <span />
      {children}
      <span />
    </div>
  );
}

function GoogleMark() {
  return (
    <svg className="google-mark" viewBox="0 0 48 48" width="18" height="18" aria-hidden="true">
      <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z" />
      <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z" />
      <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z" />
      <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z" />
    </svg>
  );
}

function GoogleButton({ google, divider }: { google: GoogleAuth; divider: string }) {
  const unavailable = google.enabled === false;
  return (
    <div className="social-block">
      <AuthDivider>{divider}</AuthDivider>
      <button
        type="button"
        className="google-button"
        onClick={google.start}
        disabled={google.opening || unavailable || google.enabled === null}
        aria-busy={google.opening}
      >
        {google.opening ? <span className="google-spinner" aria-hidden="true" /> : <GoogleMark />}
        {google.opening ? "Opening Google…" : "Continue with Google"}
      </button>
      {unavailable && <small className="auth-note">Google sign-in isn’t set up on this server yet. Use your email and password.</small>}
    </div>
  );
}

function GoogleLinkScreen({
  request,
  busy,
  onLink,
  onSeparate,
  onCancel,
}: {
  request: GoogleLinkRequest;
  busy: boolean;
  onLink: (password: string) => void;
  onSeparate: () => void;
  onCancel: () => void;
}) {
  const [confirmed, setConfirmed] = useState(false);
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const password = String(new FormData(event.target as HTMLFormElement).get("password") ?? "");
    if (confirmed && password) onLink(password);
  };
  return (
    <main className="auth-screen">
      <AuthHeader />
      <section className="auth-intro signin-intro">
        <p className="eyebrow">LINK YOUR GOOGLE ACCOUNT</p>
        <h1>You already have an account.</h1>
        <p>
          A Sunpocket account already uses <strong>{request.email ?? "this email"}</strong>. To sign in with Google from now on,
          confirm it’s yours with its password. Your plans, preferences and calendar connection stay as they are.
        </p>
      </section>
      <form className="auth-form" onSubmit={submit}>
        <label>
          Sunpocket password for {request.email ?? "this account"}
          <PasswordInput placeholder="Enter your password" />
        </label>
        <label className="terms">
          <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          <span>
            Link Google{request.googleName ? ` (${request.googleName})` : ""} to this account, so I can sign in with either.
          </span>
        </label>
        <PrimaryButton type="submit" icon="8197c.svg" disabled={busy || !confirmed}>
          {busy ? "Linking…" : "Link and sign in"}
        </PrimaryButton>
      </form>
      <div className="link-alternatives">
        <button type="button" className="text-button" onClick={onSeparate} disabled={busy}>
          Use a separate new account instead
        </button>
        <button type="button" className="text-button" onClick={onCancel} disabled={busy}>
          Cancel
        </button>
      </div>
    </main>
  );
}

function SignIn({ go, onSignIn, busy, google }: { go: Go; onSignIn: SignInHandler; busy: boolean; google: GoogleAuth }) {
  const legacyEmail = getLegacyEmail();
  const [email, setEmail] = useState(legacyEmail ?? "");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const password = String(new FormData(event.target as HTMLFormElement).get("password") ?? "");
    onSignIn(email, password, undefined, false);
  };
  return (
    <main className="auth-screen">
      <AuthHeader />
      <section className="auth-intro signin-intro">
        <p className="eyebrow">A LITTLE MORE ROOM FOR YOUR DAY</p>
        <h1>Welcome back.</h1>
        <p>Your plans, a little more in tune with the weather.</p>
      </section>
      <div className="weather-note">
        <Icon src="07e42.svg" size={35} />
        <div>
          <strong>Make space for the sunshine.</strong>
          <span>A thoughtful plan for whatever’s outside.</span>
        </div>
      </div>
      <form className="auth-form" onSubmit={submit}>
        <label>
          Email address
          <input
            type="email"
            placeholder="you@example.com"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </label>
        <label>
          Password
          <PasswordInput placeholder="Enter your password" />
        </label>
        {legacyEmail && (
          <small className="auth-note">
            Sunpocket now uses passwords. If you used it before with {legacyEmail}, choose{" "}
            <button type="button" className="text-button" onClick={() => go("signup")}>
              Create an account
            </button>{" "}
            with the same email to keep your plans.
          </small>
        )}
        <button
          type="button"
          className="forgot"
          onClick={() =>
            window.alert("Password reset by email isn't available yet. Ask whoever runs this Sunpocket server to help.")
          }
        >
          Forgot password?
        </button>
        <PrimaryButton type="submit" icon="8197c.svg" disabled={busy}>
          {busy ? "Signing in…" : "Sign in"}
        </PrimaryButton>
      </form>
      <GoogleButton google={google} divider="or" />
      <p className="switch-auth">
        New to Sunpocket? <button onClick={() => go("signup")}>Create an account</button>
      </p>
      <p className="privacy">Your day is yours. We never sell your personal data.</p>
    </main>
  );
}

function SignUp({ go, onSignIn, busy, google }: { go: Go; onSignIn: SignInHandler; busy: boolean; google: GoogleAuth }) {
  const [terms, setTerms] = useState(true);
  const [name, setName] = useState("");
  const [email, setEmail] = useState(getLegacyEmail() ?? "");
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const password = String(new FormData(event.target as HTMLFormElement).get("password") ?? "");
    if (terms) onSignIn(email, password, name, true);
  };
  return (
    <main className="auth-screen signup-screen">
      <AuthHeader />
      <section className="auth-intro">
        <p className="eyebrow">GOOD DAYS START WITH A LITTLE SPACE</p>
        <h1>Make the day yours.</h1>
        <p>Create an account for plans that work with your life—and the forecast.</p>
      </section>
      <form className="auth-form signup-form" onSubmit={submit}>
        <label>
          Full name
          <input placeholder="Your name" required value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        <label>
          Email address
          <input
            type="email"
            placeholder="you@example.com"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </label>
        <label>
          Password
          <PasswordInput placeholder="Create a password" pattern={".*\\d.*"} title="Use at least 8 characters, including a number." />
          <small>Use at least 8 characters, including a number.</small>
        </label>
        <label className="terms">
          <input
            type="checkbox"
            checked={terms}
            onChange={(event) => setTerms(event.target.checked)}
          />
          <span>I agree to the Terms of service and Privacy policy.</span>
        </label>
        <PrimaryButton type="submit" icon="8197c.svg" disabled={busy || !terms}>
          {busy ? "Creating account…" : "Create account"}
        </PrimaryButton>
      </form>
      <GoogleButton google={google} divider="or" />
      <p className="switch-auth">
        Already have an account? <button onClick={() => go("signin")}>Sign in</button>
      </p>
      <div className="promise">
        <Icon src="64b60.svg" size={18} />
        Suggestions, never surprises. You approve every change to your day.
      </div>
    </main>
  );
}

// ── Weather summary (shared) ───────────────────────────────────────────────

function WeatherSummary({
  forecast,
  detailed = false,
  unit,
}: {
  forecast: Forecast | null;
  detailed?: boolean;
  unit: Unit;
}) {
  const hours = upcomingHours(forecast);
  const picks = [0, 2, 4, 6].map((i) => hours[i]).filter(Boolean);
  return (
    <section className={`weather-summary ${detailed ? "detailed" : ""}`}>
      <div className="forecast-line">
        <Icon src="0fe59.svg" />
        {forecast ? outlook(hours) : "Choose a location to see the forecast."}
      </div>
      {detailed && picks.length > 0 && (
        <div className="hourly">
          {picks.map((hour, i) => (
            <div key={hour.time_epoch}>
              <span>{i === 0 ? "Now" : hourLabel(hour)}</span>
              <WeatherIcon src={hour.condition_icon} size={28} alt={hour.condition_text} />
              <strong>{temp(hour.temp_c, unit)}</strong>
              <span>{hour.chance_of_rain}% rain</span>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

function sessionWeatherLine(c: Candidate, unit: Unit) {
  if (c.provisional) return "Forecast not out yet · we’ll check it closer to the day";
  const w = c.weather;
  return `${w.condition_text ?? "Forecast"} · ${temp(w.temp_c, unit)} · ${Math.round(w.chance_of_rain)}% rain · ${Math.round(w.wind_kph)} kph wind`;
}

// ── Today ──────────────────────────────────────────────────────────────────

function Today({
  go,
  location,
  forecast,
  unit,
  acceptedPlan,
  pendingPlan,
  goal,
  onPickLocation,
  onGenerate,
  onRefresh,
  onOpenPlan,
  top,
}: {
  go: Go;
  location: Location | null;
  forecast: Forecast | null;
  unit: Unit;
  acceptedPlan: Plan | null;
  pendingPlan: Plan | null;
  goal: Goal | null;
  onPickLocation: (r: LocationResult) => void;
  onGenerate: () => void;
  onRefresh: () => void;
  onOpenPlan: (plan: Plan) => void;
  top?: React.ReactNode;
}) {
  const today = todayIn(location?.timezone);
  // A plan whose runs have all ended no longer counts as current.
  const acceptedRuns = upcomingSessions(acceptedPlan);
  const suggestedRuns = upcomingSessions(pendingPlan);
  const current = acceptedRuns.length ? acceptedPlan : null;
  const suggestion = suggestedRuns.length ? pendingPlan : null;
  const shownPlan = current ?? suggestion;
  const shownRuns = current ? acceptedRuns : suggestedRuns;
  const planEnded = acceptedPlan !== null && !current;
  return (
    <>
      <main className="page today-page">
        {top}
        <header className="app-header">
          <Brand />
          <div className="header-actions">
            <button className="text-button" onClick={() => go("assistant")}>
              Ask
            </button>
            <button className="icon-button" onClick={() => go("plan")} aria-label="Add plan">
              <Icon src="13e9c.svg" />
            </button>
          </div>
        </header>
        <section className="day-heading">
          <p>{longDate(today)}</p>
          <div>
            <h1>Today</h1>
            <span>{location ? location.name : "No location yet"}</span>
          </div>
        </section>
        {!location ? (
          <section className="ai-invite">
            <div>
              <Icon src="2c00e.svg" size={17} />
              <strong>Where are you active?</strong>
            </div>
            <p>Pick a location so we can plan around its forecast.</p>
            <LocationSearch onPick={onPickLocation} />
          </section>
        ) : (
          <WeatherSummary forecast={forecast} detailed unit={unit} />
        )}
        <section className="agenda">
          <div className="section-heading">
            <h2>Your plan</h2>
            {current ? (
              <button className="heading-action" onClick={() => onOpenPlan(current)}>
                View schedule
              </button>
            ) : (
              <span>{suggestion ? "Suggested · not accepted" : "Not planned"}</span>
            )}
          </div>
          {shownRuns.length === 0 && (
            <div className="empty-agenda">
              <strong>{planEnded ? "Your last plan has ended" : "Nothing planned yet"}</strong>
              <span>
                {location && goal
                  ? "Press Find my best schedule to get suggested times for the next few days."
                  : "Set your location and activities to get suggested times."}
              </span>
            </div>
          )}
          {shownPlan &&
            shownRuns.map((session) => {
              const warn = !session.eligible;
              return (
                <button
                  className={`agenda-item ${current ? "" : "suggested"}`}
                  key={session.id}
                  onClick={() => onOpenPlan(shownPlan)}
                >
                  <span className="activity-symbol">
                    <Icon src={RUN_ICON} />
                  </span>
                  <span className="agenda-copy">
                    <strong>
                      {dayLabel(session.start.slice(0, 10), today)} · {session.activity_label ?? "Session"}{session.locked ? " · Locked" : ""}
                    </strong>
                    <span>
                      {timeRange(session.start, session.end)} ·{" "}
                      {minutesBetween(session.start, session.end)} minutes
                    </span>
                    <small className={warn ? "warning" : ""}>
                      {warn
                        ? `Outside your limits · ${session.violations.join("; ")}`
                        : sessionWeatherLine(session, unit)}
                    </small>
                  </span>
                  <Icon src="aa1f8.svg" size={14} />
                </button>
              );
            })}
        </section>
        {location && goal && suggestion && (
          <section className="ai-invite">
            <div>
              <Icon src="2c00e.svg" size={17} />
              <strong>
                {current ? "A suggested update is waiting" : "Your suggested times are ready"}
              </strong>
            </div>
            <p>
              {current
                ? "Review the proposed changes before anything moves."
                : "Review them, swap any time you don’t like, then accept to add them to your plan."}
            </p>
            <PrimaryButton icon="8197c.svg" onClick={() => onOpenPlan(suggestion)}>
              Review and accept
            </PrimaryButton>
          </section>
        )}
        {location && goal && !suggestion && (
          <section className="ai-invite">
            <div>
              <Icon src="2c00e.svg" size={17} />
              <strong>{current ? "Weather changes. Your plan can too." : "Plan your week"}</strong>
            </div>
            <p>
              {current
                ? "Check the latest forecast and review any suggested moves."
                : "Your activities, fitted around your commitments and the forecast."}
            </p>
            <PrimaryButton icon="8197c.svg" onClick={current ? onRefresh : onGenerate}>
              {current ? "Check latest forecast" : "Find my best schedule"}
            </PrimaryButton>
            {current && (
              <button className="text-button invite-secondary" onClick={() => onOpenPlan(current)}>
                Manage your schedule
              </button>
            )}
          </section>
        )}
      </main>
      <BottomNav screen="today" go={go} />
    </>
  );
}

// ── Weather ────────────────────────────────────────────────────────────────

function Weather({
  go,
  locations,
  location,
  setLocationId,
  forecast,
  unit,
  setUnit,
  prefs,
  acceptedPlan,
  forecastAlerts,
}: {
  go: Go;
  locations: Location[];
  location: Location | null;
  setLocationId: (id: number) => void;
  forecast: Forecast | null;
  unit: Unit;
  setUnit: (unit: Unit) => void;
  prefs: Prefs | null;
  acceptedPlan: Plan | null;
  forecastAlerts: boolean;
}) {
  const today = todayIn(location?.timezone);
  const hours = upcomingHours(forecast);
  const now = hours[0];
  const nextRun = acceptedPlan?.sessions.find((s) => Date.parse(s.end) > Date.now());
  return (
    <>
      <main className="page weather-page">
        <header className="weather-header">
          <div>
            <p>{longDate(today)}</p>
            <h1>{location ? `${location.name} weather` : "Weather"}</h1>
            <select
              className="weather-location"
              value={location?.id ?? ""}
              onChange={(event) =>
                event.target.value === "add" ? go("you") : setLocationId(Number(event.target.value))
              }
              aria-label="Forecast location"
            >
              {!location && <option value="">Choose a location</option>}
              {locations.map((l) => (
                <option key={l.id} value={l.id}>
                  {[l.name, l.region].filter(Boolean).join(", ")}
                </option>
              ))}
              <option value="add">＋ Add a location…</option>
            </select>
          </div>
          <button
            className="unit-toggle"
            onClick={() => setUnit(unit === "C" ? "F" : "C")}
            aria-label="Change temperature unit"
          >
            °{unit}
          </button>
        </header>
        {now && (
          <section className="current-weather">
            <div className="current-condition">
              <WeatherIcon src={now.condition_icon} size={42} alt={now.condition_text} />
              <div>
                <strong>{temp(now.temp_c, unit)}</strong>
                <span>Feels like {temp(now.feelslike_c, unit)}</span>
              </div>
            </div>
            <div className="current-copy">
              <h2>{outlook(hours)}</h2>
              <p>
                {now.condition_text}, wind {Math.round(now.wind_kph)} kph.
                {prefs &&
                  ` Your comfortable range is ${rangeLabel(
                    prefs.preferred.ideal_temp_min_c,
                    prefs.preferred.ideal_temp_max_c,
                    unit,
                  )} and you skip sessions above ${prefs.limits.max_rain_chance}% rain.`}
              </p>
            </div>
          </section>
        )}
        <section className="weather-hours">
          <div className="section-heading">
            <h2>Next hours</h2>
            <span>{location?.name ?? "—"}</span>
          </div>
          <WeatherSummary forecast={forecast} detailed unit={unit} />
        </section>
        {forecast && (
          <section className="forecast-list">
            <h2>{forecast.days.length}-day forecast</h2>
            {forecast.days.map((day) => {
              if (day.hours.length === 0) {
                return (
                  <article key={day.date}>
                    <div>
                      <strong>{dayLabel(day.date, today)}</strong>
                      <span>No forecast data for this day</span>
                    </div>
                  </article>
                );
              }
              // Early afternoon by wall clock (index 13 is off on DST days or with missing hours).
              const midday =
                day.hours.find((h) => h.time.endsWith(" 13:00")) ??
                day.hours.find((h) => h.time.endsWith(" 12:00")) ??
                day.hours[Math.floor(day.hours.length / 2)];
              const temps = day.hours.map((h) => h.temp_c);
              const rain = Math.max(...day.hours.map((h) => h.chance_of_rain));
              return (
                <article key={day.date}>
                  <WeatherIcon src={midday.condition_icon} size={26} alt={midday.condition_text} />
                  <div>
                    <strong>{dayLabel(day.date, today)}</strong>
                    <span>{midday.condition_text}</span>
                  </div>
                  <small>{rain}% rain</small>
                  <p>
                    <strong>{temp(Math.max(...temps), unit)}</strong> / {temp(Math.min(...temps), unit)}
                  </p>
                </article>
              );
            })}
            {forecast.fallback_reason && <p className="forecast-source warn">{forecast.fallback_reason}. Later days are tentative.</p>}
            {forecast.stale && <p className="forecast-source warn">Couldn’t reach the weather service; showing the last saved forecast.</p>}
            <p className="forecast-source">
              {forecast.provider === "open-meteo" ? (
                <>
                  Forecast data by <a href="https://open-meteo.com/" target="_blank" rel="noreferrer">Open-Meteo.com</a> (CC BY 4.0)
                  {forecast.missing_hours ? ` · ${forecast.missing_hours} hour(s) unavailable and left out` : ""}
                </>
              ) : (
                <>Forecast data by WeatherAPI.com</>
              )}
            </p>
          </section>
        )}
        <section className="weather-plan-note">
          <Icon src="2c00e.svg" size={18} />
          <div>
            <strong>Next session · Alerts {forecastAlerts ? "on" : "off"}</strong>
            <p>
              {nextRun
                ? `${dayLabel(nextRun.start.slice(0, 10), today)} ${timeRange(nextRun.start, nextRun.end)} · ${Math.round(nextRun.weather.chance_of_rain)}% rain`
                : "Nothing planned yet"}
            </p>
          </div>
          <button onClick={() => go("plan")}>View plan</button>
        </section>
      </main>
      <BottomNav screen="weather" go={go} />
    </>
  );
}

// ── Plan: activities + commitments (user flow steps 2–3) ────────────────────

function CommitmentCard({
  commitment,
  today,
  startEditing,
  onSave,
  onDelete,
}: {
  commitment: AvailabilityException;
  today: string;
  startEditing: boolean;
  onSave: (body: ExceptionInput) => Promise<boolean>;
  onDelete: () => Promise<boolean>;
}) {
  const [editing, setEditing] = useState(startEditing);
  const [confirming, setConfirming] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [draft, setDraft] = useState<ExceptionInput>({
    date: commitment.date,
    start_local: commitment.start_local,
    end_local: commitment.end_local,
    kind: "blocked",
    note: commitment.note,
  });
  const update = (patch: Partial<ExceptionInput>) => setDraft((d) => ({ ...d, ...patch }));
  const days = Array.from({ length: 7 }, (_, i) => addDays(today, i));
  if (!days.includes(draft.date)) days.unshift(draft.date);
  const s = hhmm(draft.start_local);
  const e = hhmm(draft.end_local);

  const finish = async () => {
    if (draft.end_local <= draft.start_local) {
      window.alert("The end time needs to be after the start time.");
      return;
    }
    if (await onSave(draft)) setEditing(false);
  };

  const confirmDelete = async () => {
    setDeleting(true);
    const ok = await onDelete(); // on success this card unmounts
    if (!ok) {
      setDeleting(false);
      setConfirming(false);
    }
  };

  const name = draft.note?.trim() || "this commitment";

  return (
    <article
      className={`activity-card ${editing ? "editing" : ""} ${confirming ? "confirming" : ""}`}
      aria-busy={deleting}
      onKeyDown={(ev) => ev.key === "Escape" && confirming && !deleting && setConfirming(false)}
    >
      <div className="activity-title">
        <Icon src={COMMITMENT_ICON} size={18} />
        <input
          value={draft.note ?? ""}
          onChange={(ev) => update({ note: ev.target.value })}
          aria-label="Commitment name"
          placeholder="Class, work, practice…"
          readOnly={!editing}
        />
        <button
          type="button"
          className="card-delete"
          onClick={() => setConfirming(true)}
          disabled={deleting}
          aria-label={`Delete ${name}`}
          title="Delete commitment"
        >
          <TrashIcon />
        </button>
      </div>
      {editing ? (
        <div className="time-grid three">
          <label>
            DAY
            <select value={draft.date} onChange={(ev) => update({ date: ev.target.value })}>
              {days.map((d) => (
                <option key={d} value={d}>
                  {dayLabel(d, today)}
                </option>
              ))}
            </select>
          </label>
          <label>
            FROM
            <input
              type="time"
              value={draft.start_local}
              onChange={(ev) => update({ start_local: ev.target.value })}
            />
          </label>
          <label>
            TO
            <input
              type="time"
              value={draft.end_local}
              onChange={(ev) => update({ end_local: ev.target.value })}
            />
          </label>
        </div>
      ) : (
        <div className="time-grid">
          <label>
            WHEN
            <input
              readOnly
              value={`${dayLabel(draft.date, today)} · ${clock(s.hour, s.minute)}–${clock(e.hour, e.minute)}`}
            />
          </label>
          <label>
            BLOCKS
            <input readOnly value="All activities" />
          </label>
        </div>
      )}
      {confirming ? (
        <div className="delete-confirm" role="group" aria-label={`Confirm deleting ${name}`}>
          <p>
            Delete <strong>{name}</strong>? Activities can be scheduled in this time again.
          </p>
          <div>
            <button type="button" onClick={() => setConfirming(false)} disabled={deleting} autoFocus>
              Cancel
            </button>
            <button type="button" className="danger" onClick={confirmDelete} disabled={deleting}>
              {deleting ? "Deleting…" : "Delete"}
            </button>
          </div>
        </div>
      ) : (
        <div className="activity-settings">
          <span className="activity-type">Commitment</span>
          {editing ? (
            <button className="done-editing" onClick={finish}>
              Done
            </button>
          ) : (
            <button className="done-editing" onClick={() => setEditing(true)}>
              Edit
            </button>
          )}
        </div>
      )}
    </article>
  );
}

// ── Your schedule (view + quick manage, on the Plan page) ──────────────────

const RISK_HIGH_BELOW = 0.5;
const RISK_MEDIUM_BELOW = 0.7; // matches the planner's RISK_WARNING_P_FEASIBLE

function riskBadge(session: PlanSession, planHasRisk: boolean) {
  if (session.provisional) return { level: "unknown", text: "Forecast not out yet", title: "This day is past the forecast, so its risk can’t be estimated yet." };
  const p = session.risk?.p_feasible;
  if (p == null)
    return {
      level: "unknown",
      text: planHasRisk ? "Risk unknown" : "Risk n/a",
      title: "The ensemble forecast isn’t available for this session.",
    };
  const level = p < RISK_HIGH_BELOW ? "high" : p < RISK_MEDIUM_BELOW ? "medium" : "low";
  return {
    level,
    text: `${level === "low" ? "Low" : level === "medium" ? "Medium" : "High"} risk · ${Math.round(p * 100)}%`,
    title: `${Math.round(p * 100)}% of ensemble forecast runs keep this time within your weather limits (a frequency, not a guarantee).`,
  };
}

function ScheduleItem({
  session,
  planId,
  today,
  unit,
  editable,
  planHasRisk,
  onSwap,
  onLock,
  onRemove,
}: {
  session: PlanSession;
  planId: number;
  today: string;
  unit: Unit;
  editable: boolean;
  planHasRisk: boolean;
  onSwap: (sessionId: number, candidateId: number, override?: boolean) => Promise<boolean>;
  onLock: (sessionId: number, locked: boolean) => void;
  onRemove: (sessionId: number) => Promise<boolean>;
}) {
  const [mode, setMode] = useState<"view" | "picking" | "removing">("view");
  const [saving, setSaving] = useState(false);
  const started = Date.parse(session.start) <= Date.now();
  const canEdit = editable && !started;
  const risk = riskBadge(session, planHasRisk);
  const suitability = session.utility?.total;
  const overridden = session.overridden && session.overridden.length > 0;
  const label = session.activity_label ?? "Session";

  const pick = async (candidateId: number, override = false) => {
    setSaving(true);
    const ok = await onSwap(session.id, candidateId, override);
    setSaving(false);
    if (ok) setMode("view");
    return ok;
  };
  const remove = async () => {
    setSaving(true);
    if (!(await onRemove(session.id))) {
      setSaving(false);
      setMode("view");
    }
  };

  return (
    <li className={`sched-item${mode === "removing" ? " confirming" : ""}${session.locked ? " locked" : ""}`} aria-busy={saving}>
      <div className="sched-main">
        <div className="sched-when">
          <strong>{dayLabel(session.start.slice(0, 10), today)}</strong>
          <span>{timeRange(session.start, session.end)}</span>
        </div>
        <div className="sched-body">
          <div className="sched-title">
            <Icon src={RUN_ICON} size={16} />
            <strong>{label}</strong>
            <span>{minutesBetween(session.start, session.end)} min</span>
            {session.locked && <span className="sched-lock">Locked</span>}
          </div>
          <div className="sched-weather">
            <WeatherIcon src={session.weather.condition_icon} size={20} alt="" />
            <span>{sessionWeatherLine(session, unit)}</span>
          </div>
          <div className="sched-badges">
            <span className="sched-badge score" title="How well this time matches your preferred conditions (0–100%)">
              {suitability == null ? "Match n/a" : `${Math.round(suitability * 100)}% match`}
            </span>
            <span className={`sched-badge risk-${risk.level}`} title={risk.title}>
              {risk.text}
            </span>
            {overridden ? (
              <span className="sched-badge warn" title={session.overridden!.join("; ")}>
                Chosen outside your limits
              </span>
            ) : (
              !session.eligible && (
                <span className="sched-badge warn" title={session.violations.join("; ")}>
                  Outside your limits
                </span>
              )
            )}
          </div>
        </div>
      </div>

      {canEdit && mode === "view" && (
        <div className="sched-actions">
          <button onClick={() => setMode("picking")}>Change time</button>
          <button className={session.locked ? "on" : ""} aria-pressed={session.locked} onClick={() => onLock(session.id, !session.locked)}>
            {session.locked ? "Unlock" : "Lock"}
          </button>
          <button className="remove" onClick={() => setMode("removing")}>
            Remove
          </button>
        </div>
      )}
      {started && editable && <small className="sched-note">Started · its time can’t be changed.</small>}

      {canEdit && mode === "picking" && (
        <SchedulePicker
          planId={planId}
          sessionId={session.id}
          title={`Move ${label.toLowerCase()} to…`}
          today={today}
          unit={unit}
          onPick={pick}
          onCancel={() => setMode("view")}
        />
      )}
      {canEdit && mode === "removing" && (
        <div className="delete-confirm" role="group" aria-label="Confirm removing this session">
          <p>
            Remove the <strong>{dayLabel(session.start.slice(0, 10), today)} {timeRange(session.start, session.end)}</strong> session?
          </p>
          <div>
            <button type="button" onClick={() => setMode("view")} disabled={saving} autoFocus>
              Cancel
            </button>
            <button type="button" className="danger" onClick={remove} disabled={saving}>
              {saving ? "Removing…" : "Remove"}
            </button>
          </div>
        </div>
      )}
    </li>
  );
}

function YourSchedule({
  acceptedPlan,
  pendingPlan,
  focusId,
  revealKey,
  unit,
  busy,
  canGenerate,
  onFocus,
  onAccept,
  onSwap,
  onLock,
  onRemove,
  onOpenDetails,
  exportPanel,
}: {
  acceptedPlan: Plan | null;
  pendingPlan: Plan | null;
  focusId: number | null;
  revealKey: number;
  unit: Unit;
  busy: boolean;
  canGenerate: boolean;
  onFocus: (plan: Plan) => void;
  onAccept: (plan: Plan) => void;
  onSwap: (sessionId: number, candidateId: number, override?: boolean) => Promise<boolean>;
  onLock: (sessionId: number, locked: boolean) => void;
  onRemove: (sessionId: number) => Promise<boolean>;
  onOpenDetails: (plan: Plan) => void;
  exportPanel: (plan: Plan | null) => React.ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => {
    if (revealKey > 0) ref.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [revealKey]);

  // A plan whose sessions have all ended no longer counts as current (same rule as Today).
  const current = upcomingSessions(acceptedPlan).length ? acceptedPlan : null;
  const suggestion = pendingPlan && pendingPlan.status !== "superseded" && pendingPlan.status !== "accepted" ? pendingPlan : null;
  const options = [suggestion, current].filter((p): p is Plan => p !== null);
  const plan = options.find((p) => p.id === focusId) ?? options[0] ?? null;

  if (!plan) {
    return (
      <section className="your-schedule" id="your-schedule" ref={ref} aria-labelledby="your-schedule-title">
        <div className="section-heading">
          <h2 id="your-schedule-title">Your schedule</h2>
          <span>Not planned</span>
        </div>
        <div className="empty-agenda">
          <strong>{acceptedPlan ? "Your last plan has ended" : "No schedule yet"}</strong>
          <span>
            {canGenerate
              ? "Set your activities and commitments below, then press Find my best schedule. It will appear here."
              : "Choose a location on the You tab, then add an activity below."}
          </span>
        </div>
      </section>
    );
  }

  const today = todayIn(plan.location.timezone);
  const sessions = [...plan.sessions].sort((a, b) => a.start.localeCompare(b.start));
  const totalMinutes = sessions.reduce((t, s) => t + minutesBetween(s.start, s.end), 0);
  const pending = plan.status === "draft" || plan.status === "proposed";
  const editable = plan.status !== "superseded";
  const changes = (plan.changes ?? []).filter((c) => c.type !== "unchanged");
  const range = `${formatDate(plan.range.start, { month: "short", day: "numeric" })}–${formatDate(plan.range.end, { month: "short", day: "numeric" })}`;
  const tabLabel = (p: Plan) => (p.status === "accepted" ? "Current plan" : p.status === "proposed" ? "Suggested update" : "Suggested");

  return (
    <section className="your-schedule" id="your-schedule" ref={ref} aria-labelledby="your-schedule-title">
      <div className="section-heading">
        <h2 id="your-schedule-title">Your schedule</h2>
        <span className={pending ? "pending" : "accepted"}>{pending ? "Suggested · not accepted" : "Accepted"}</span>
      </div>
      {options.length > 1 && (
        <div className="sp-views sched-tabs" role="tablist" aria-label="Which plan to show">
          {options.map((p) => (
            <button key={p.id} role="tab" aria-selected={p.id === plan.id} className={p.id === plan.id ? "on" : ""} onClick={() => onFocus(p)}>
              {tabLabel(p)}
            </button>
          ))}
        </div>
      )}
      <p className="sched-summary">
        {plan.location.name} · {range} · {sessions.length} of {planTarget(plan)} sessions · {totalMinutes} min
      </p>
      {pending && plan.notes && <p className="sched-note">{plan.notes}</p>}
      {plan.status === "proposed" && changes.length > 0 && (
        <ul className="sched-changes" aria-label="Changes from your current plan">
          {changes.map((c, i) => (
            <li key={i}>
              <strong>{c.type === "moved" ? "Moved" : c.type === "added" ? "Added" : "Dropped"}</strong>
              {c.before && (
                <s>
                  {dayLabel(c.before.start.slice(0, 10), today)} {timeRange(c.before.start, c.before.end)}
                </s>
              )}
              {c.before && c.after && " → "}
              {c.after && (
                <span>
                  {dayLabel(c.after.start.slice(0, 10), today)} {timeRange(c.after.start, c.after.end)}
                </span>
              )}
              {c.reason && <small>{c.reason}</small>}
            </li>
          ))}
        </ul>
      )}
      {sessions.length === 0 ? (
        <div className="empty-agenda">
          <strong>{pending ? "No times fit" : "No sessions in this plan"}</strong>
          <span>
            {pending
              ? "Try widening your planning hours or loosening your weather limits."
              : "Use More options to add a session."}
          </span>
        </div>
      ) : (
        <ul className="sched-list">
          {sessions.map((s) => (
            <ScheduleItem
              key={s.id}
              session={s}
              planId={plan.id}
              today={today}
              unit={unit}
              editable={editable}
              planHasRisk={plan.risk_available ?? false}
              onSwap={onSwap}
              onLock={onLock}
              onRemove={onRemove}
            />
          ))}
        </ul>
      )}
      <div className="sched-footer">
        {pending && sessions.length > 0 && (
          <PrimaryButton icon="418aa.svg" onClick={() => onAccept(plan)} disabled={busy}>
            {plan.status === "proposed" ? "Accept updated plan" : "Accept plan"}
          </PrimaryButton>
        )}
        {sessions.length > 0 && exportPanel(plan)}
        <div className="sched-links">
          <button className="text-button" onClick={() => onOpenDetails(plan)}>
            More options: add a session, re-plan, why each time →
          </button>
        </div>
        <small>
          {pending
            ? current
              ? "Your current plan stays as it is until you accept this one."
              : "Nothing is saved to your week until you accept."
            : "Changes save right away. Locked sessions stay put when the forecast updates."}
        </small>
      </div>
    </section>
  );
}

function PlanScreen({
  go,
  location,
  forecast,
  unit,
  goal,
  goals,
  catalog,
  locations,
  onUpdateGoal,
  onCreateGoal,
  onArchiveGoal,
  calendarPanel,
  onToggleExcluded,
  commitments,
  newCommitmentId,
  onAddCommitment,
  onSaveCommitment,
  onDeleteCommitment,
  onGenerate,
  schedule,
}: {
  go: Go;
  location: Location | null;
  forecast: Forecast | null;
  unit: Unit;
  goal: Goal | null;
  goals: Goal[];
  schedule: React.ReactNode;
  catalog: ActivityInfo[];
  locations: Location[];
  onUpdateGoal: (id: number, patch: Partial<GoalInput>) => void;
  onCreateGoal: (body: GoalInput) => Promise<void>;
  onArchiveGoal: (id: number) => Promise<void>;
  calendarPanel: React.ReactNode;
  onToggleExcluded: (id: number, excluded: boolean) => void;
  commitments: AvailabilityException[];
  newCommitmentId: number | null;
  onGoalChange: (patch: Partial<GoalInput>) => void;
  onAddCommitment: () => void;
  onSaveCommitment: (id: number, body: ExceptionInput) => Promise<boolean>;
  onDeleteCommitment: (id: number) => Promise<boolean>;
  onGenerate: () => void;
}) {
  const today = todayIn(location?.timezone);
  const visible = commitments
    .filter((c) => c.kind === "blocked" && c.date >= today)
    .sort((a, b) => (a.date + a.start_local).localeCompare(b.date + b.start_local));
  const manual = visible.filter((c) => (c.source ?? "manual") === "manual");
  const imported = visible.filter((c) => (c.source ?? "manual") !== "manual");
  return (
    <>
      <main className="page plan-page">
        <TopContext
          title={location ? `Plan · ${location.name}` : "Plan"}
          onBack={() => go("today")}
          action={
            <button className="text-button" onClick={() => go("today")}>
              Done
            </button>
          }
        />
        <section className="page-intro">
          <h1>What’s in your week?</h1>
          <p>Choose your activities and add classes or other commitments. Every activity is fitted around them, together.</p>
        </section>
        {schedule}
        <div className="plan-divider" role="separator" aria-label="Plan settings">
          <span>Plan settings</span>
        </div>
        <WeatherSummary forecast={forecast} unit={unit} />
        <h2 className="plan-section-title">Activities</h2>
        <GoalsEditor goals={goals} catalog={catalog} locations={locations} onUpdate={onUpdateGoal} onCreate={onCreateGoal} onArchive={onArchiveGoal} />
        <h2 className="plan-section-title">Commitments</h2>
        {calendarPanel}
        <section className="activity-list">
          {imported.map((c) => (
            <ImportedCommitmentCard key={c.id} c={c} onToggle={(ex) => onToggleExcluded(c.id, ex)} />
          ))}
          {manual.map((c) => (
            <CommitmentCard
              key={c.id}
              commitment={c}
              today={today}
              startEditing={c.id === newCommitmentId}
              onSave={(body) => onSaveCommitment(c.id, body)}
              onDelete={() => onDeleteCommitment(c.id)}
            />
          ))}
          {visible.length === 0 && (
            <div className="empty-agenda">
              <strong>No commitments</strong>
              <span>Add classes, work or practice, or import your Google Calendar, so nothing is scheduled during them.</span>
            </div>
          )}
        </section>
        <button className="add-activity" onClick={onAddCommitment}>
          <span>＋</span>Add a commitment
        </button>
        <div className="schedule-action">
          <PrimaryButton icon="2f5d2.svg" onClick={onGenerate} disabled={!location || !goal}>
            {goals.length > 1 ? `Plan all ${goals.length} activities` : "Find my best schedule"}
          </PrimaryButton>
          <small>
            {location
              ? `Uses the ${forecast ? `${forecast.days.length}-day ` : ""}forecast. You approve every change.`
              : "Choose a location on the You tab first."}
          </small>
        </div>
      </main>
      <BottomNav screen="plan" go={go} />
    </>
  );
}

// ── Review (user flow steps 6–8) ───────────────────────────────────────────

/** Can `c` sit alongside `others` under the goal's gap and separate-day rules? */
/** Rules of the goal a window belongs to (multi-activity plans carry one entry per goal). */
/** Download a plan as an .ics file (the fallback to Google Calendar export). */
async function downloadIcs(planId: number) {
  try {
    const blob = await api.exportIcs(planId);
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `sunpocket-plan-${planId}.ics`;
    link.click();
    URL.revokeObjectURL(url);
  } catch (err) {
    window.alert(err instanceof Error ? err.message : "Calendar export failed");
  }
}

function planTarget(plan: Plan) {
  return plan.goals?.length ? plan.goals.reduce((n, g) => n + g.sessions_per_week, 0) : plan.goal.sessions_per_week;
}

/** Exact utility contributions (they add up to the score). */
function WhyThisTime({ utility }: { utility: Utility }) {
  const parts = [...utility.components].filter((c) => c.weight > 0).sort((a, b) => b.contribution - a.contribution);
  const max = Math.max(...parts.map((c) => c.contribution), 0.0001);
  return (
    <div className="why-breakdown">
      <div className="why-head">
        <strong>Score {utility.total.toFixed(2)}</strong>
        <span>
          {utility.confidence < 1
            ? `× ${utility.confidence} because the forecast isn’t out yet`
            : "sum of the factors below"}
        </span>
      </div>
      {parts.map((c) => (
        <div className="why-row" key={c.name}>
          <span>{c.label}</span>
          <div className="why-bar" aria-hidden="true">
            <i style={{ width: `${(c.contribution / max) * 100}%` }} className={c.known ? "" : "unknown"} />
          </div>
          <b>{c.known ? `+${c.contribution.toFixed(2)}` : "unknown"}</b>
        </div>
      ))}
    </div>
  );
}

function SessionCard({
  session,
  planId,
  index,
  today,
  unit,
  editable,
  onSwap,
  onLock,
  onRemove,
  onFeedback,
}: {
  session: PlanSession;
  planId: number;
  index: number;
  today: string;
  unit: Unit;
  editable: boolean;
  onSwap: (sessionId: number, candidateId: number, override?: boolean) => Promise<boolean>;
  onLock: (sessionId: number, locked: boolean) => void;
  onRemove: (sessionId: number) => Promise<boolean>;
  onFeedback: (candidateId: number, rating: number) => void;
}) {
  const [rated, setRated] = useState<number | null>(null);
  const [mode, setMode] = useState<"view" | "picking" | "removing">("view");
  const [saving, setSaving] = useState(false);
  const started = Date.parse(session.start) <= Date.now();
  const canEdit = editable && !started;

  const rate = (rating: number) => {
    setRated(rating);
    onFeedback(session.candidate_id, rating);
  };
  const pick = async (candidateId: number, override = false) => {
    setSaving(true);
    const ok = await onSwap(session.id, candidateId, override);
    if (ok) setMode("view");
    setSaving(false);
    return ok;
  };
  const remove = async () => {
    setSaving(true);
    if (!(await onRemove(session.id))) {
      setSaving(false);
      setMode("view");
    }
  };

  return (
    <article className={`change-card ${mode === "removing" ? "confirming" : ""}`} aria-busy={saving}>
      <div className="change-heading">
        <Icon src={RUN_ICON} size={18} />
        <strong>
          {session.activity_label ?? "Session"} {index + 1}
        </strong>
        <span>
          {session.locked ? "Locked · " : ""}
          {minutesBetween(session.start, session.end)} min
        </span>
      </div>
      <div className="after">
        <span>{dayLabel(session.start.slice(0, 10), today)}</span>
        <strong>{timeRange(session.start, session.end)}</strong>
      </div>
      <div className="session-weather">
        <WeatherIcon src={session.weather.condition_icon} size={22} alt="" />
        <span>{sessionWeatherLine(session, unit)}</span>
      </div>
      {session.explanation && <p>{session.explanation}</p>}
      {session.utility && (
        <details className="why-details">
          <summary>Why this time?</summary>
          <WhyThisTime utility={session.utility} />
        </details>
      )}
      {session.overridden && session.overridden.length > 0 ? (
        <p className="override-note">You chose this time outside your limits: {session.overridden.join("; ")}</p>
      ) : (
        !session.eligible &&
        session.violations.length > 0 && <p className="warning">Outside your limits: {session.violations.join("; ")}</p>
      )}
      {started && editable && <p>This session has started, so its time can’t be changed.</p>}

      {canEdit && mode === "view" && session.alternatives.length > 0 && (
        <div className="alt-times">
          <span>Quick picks</span>
          {session.alternatives.map((alt) => (
            <button key={alt.id} onClick={() => pick(alt.id)} title={sessionWeatherLine(alt, unit)}>
              {dayLabel(alt.start.slice(0, 10), today)} {clock(isoClock(alt.start).hour, isoClock(alt.start).minute)}
            </button>
          ))}
        </div>
      )}

      {canEdit && mode === "picking" && (
        <SchedulePicker
          planId={planId}
          sessionId={session.id}
          title={`Move ${session.activity_label ?? "session"} ${index + 1} to…`}
          today={today}
          unit={unit}
          onPick={pick}
          onCancel={() => setMode("view")}
        />
      )}

      {canEdit && mode === "removing" && (
        <div className="delete-confirm" role="group" aria-label={`Confirm removing session ${index + 1}`}>
          <p>
            Remove the <strong>{dayLabel(session.start.slice(0, 10), today)} {timeRange(session.start, session.end)}</strong>{" "}
            session? You can add another with Add a session.
          </p>
          <div>
            <button type="button" onClick={() => setMode("view")} disabled={saving} autoFocus>
              Cancel
            </button>
            <button type="button" className="danger" onClick={remove} disabled={saving}>
              {saving ? "Removing…" : "Remove"}
            </button>
          </div>
        </div>
      )}

      {canEdit && mode === "view" && (
        <div className="session-actions">
          <div>
            <button onClick={() => setMode("picking")}>Change time</button>
            <button className={session.locked ? "on" : ""} onClick={() => onLock(session.id, !session.locked)}>
              {session.locked ? "Locked" : "Lock"}
            </button>
            <button className="remove" onClick={() => setMode("removing")}>
              Remove
            </button>
          </div>
          <div>
            <button className={rated === 4 ? "on" : ""} onClick={() => rate(4)}>
              Good time
            </button>
            <button className={rated === 0 ? "on" : ""} onClick={() => rate(0)}>
              Not for me
            </button>
          </div>
        </div>
      )}
    </article>
  );
}

function Review({
  go,
  plan,
  unit,
  busy,
  onAccept,
  onSwap,
  onLock,
  onAdd,
  onRemove,
  onFeedback,
  onReplan,
  calendarExport,
}: {
  go: Go;
  plan: Plan | null;
  unit: Unit;
  busy: boolean;
  onAccept: () => void;
  onSwap: (sessionId: number, candidateId: number, override?: boolean) => Promise<boolean>;
  onLock: (sessionId: number, locked: boolean) => void;
  onAdd: (planId: number, candidateId: number, override?: boolean) => Promise<boolean>;
  onRemove: (sessionId: number) => Promise<boolean>;
  onFeedback: (candidateId: number, rating: number) => void;
  onReplan: (plan: Plan) => void;
  calendarExport?: React.ReactNode;
}) {
  // "add" = Add a session (Recommended first); "today" = I want to exercise today.
  const [adding, setAdding] = useState<null | "add" | "today">(null);
  const planId = plan?.id ?? null;
  useEffect(() => setAdding(null), [planId]);

  if (!plan) {
    return (
      <>
        <main className="page review-page">
          <TopContext title="Review" onBack={() => go("plan")} action={<span />} />
          <div className="empty-agenda">
            <strong>Nothing to review yet</strong>
            <span>Generate a schedule from the Plan tab.</span>
          </div>
        </main>
        <BottomNav screen="review" go={go} />
      </>
    );
  }
  const today = todayIn(plan.location.timezone);
  const sessions = [...plan.sessions].sort((a, b) => a.start.localeCompare(b.start));
  const totalMinutes = sessions.reduce((t, s) => t + minutesBetween(s.start, s.end), 0);
  const pending = plan.status === "draft" || plan.status === "proposed";
  const accepted = plan.status === "accepted";
  const editable = plan.status !== "superseded";
  const changes = (plan.changes ?? []).filter((c) => c.type !== "unchanged");
  const statusLabel = {
    draft: "Suggested plan · Not applied",
    proposed: "Forecast update · Not applied",
    accepted: "Your accepted plan · Editable",
    superseded: "Older version",
  }[plan.status];

  const canAdd = editable && sessions.length < planTarget(plan);
  const manualPicks = sessions.some((s) => s.locked);

  return (
    <>
      <main className="page review-page">
        <TopContext
          title={`${plan.location.name} · ${formatDate(plan.range.start, { month: "short", day: "numeric" })}–${formatDate(plan.range.end, { month: "short", day: "numeric" })}`}
          onBack={() => go(accepted ? "today" : "plan")}
          action={<span />}
        />
        <section className="review-intro">
          <span>{statusLabel}</span>
          <h1>
            {plan.status === "proposed" ? "The forecast moved." : accepted ? "Your plan." : "Let the weather lead."}
          </h1>
          <p>
            {accepted
              ? "Change a session’s time, remove one or add one. Changes save right away, and times you pick stay put when the forecast updates."
              : `${sessions.length} of ${planTarget(plan)} sessions scheduled · ${plan.stats.eligible} of ${plan.stats.candidates} open windows fit your weather limits.`}
          </p>
        </section>
        {plan.notes && !accepted && (
          <div className="empty-agenda">
            <span>{plan.notes}</span>
          </div>
        )}
        {plan.status === "proposed" && (
          <section className="changes">
            {changes.length === 0 ? (
              <div className="validation">
                <Icon src="8cc39.svg" size={16} />
                No changes needed · your sessions still fit the latest forecast
              </div>
            ) : (
              changes.map((change, i) => (
                <article className="change-card" key={i}>
                  <div className="change-heading">
                    <Icon src={RUN_ICON} size={18} />
                    <strong>
                      {change.type === "moved" ? "Moved session" : change.type === "added" ? "Added session" : "Dropped session"}
                    </strong>
                  </div>
                  {change.before && (
                    <div className="before">
                      <span>Before</span>
                      <s>
                        {dayLabel(change.before.start.slice(0, 10), today)}{" "}
                        {timeRange(change.before.start, change.before.end)}
                      </s>
                    </div>
                  )}
                  {change.after && (
                    <div className="after">
                      <span>After</span>
                      <strong>
                        {dayLabel(change.after.start.slice(0, 10), today)}{" "}
                        {timeRange(change.after.start, change.after.end)}
                      </strong>
                    </div>
                  )}
                  {change.reason && <p>{change.reason}</p>}
                </article>
              ))
            )}
          </section>
        )}
        <section className="changes">
          {sessions.map((session, index) => (
            <SessionCard
              key={session.id}
              session={session}
              index={index}
              today={today}
              unit={unit}
              editable={editable}
              planId={plan.id}
              onSwap={onSwap}
              onLock={onLock}
              onRemove={onRemove}
              onFeedback={onFeedback}
            />
          ))}
          {editable &&
            (adding ? (
              <article className="change-card">
                {adding === "today" && !canAdd && (
                  <p className="override-note">
                    Your week is already planned, so this adds one more session. Use Re-plan the rest afterwards if you’d
                    like the other sessions rebalanced around it.
                  </p>
                )}
                <SchedulePicker
                  planId={plan.id}
                  title={adding === "today" ? "Exercise today at…" : "Add a session at…"}
                  today={today}
                  unit={unit}
                  startDay={adding === "today" ? today : undefined}
                  onPick={async (candidateId, override) => {
                    const ok = await onAdd(plan.id, candidateId, override);
                    if (ok) setAdding(null);
                    return ok;
                  }}
                  onCancel={() => setAdding(null)}
                />
              </article>
            ) : (
              <div className="add-row">
                {canAdd && (
                  <button className="add-activity" onClick={() => setAdding("add")}>
                    <span>＋</span>Add a session ({sessions.length} of {planTarget(plan)} this week)
                  </button>
                )}
                <button className="add-activity today" onClick={() => setAdding("today")}>
                  <span>☀</span>I want to exercise today
                </button>
              </div>
            ))}
          {editable && manualPicks && (
            <button className="text-button replan-rest" onClick={() => onReplan(plan)}>
              Re-plan the rest around my picks
            </button>
          )}
        </section>
        {sessions.length > 0 ? (
          <div className="validation">
            <Icon src="8cc39.svg" size={16} />
            No overlaps · {sessions.length} {sessions.length === 1 ? "session" : "sessions"} · {totalMinutes} minutes
          </div>
        ) : (
          <div className="empty-agenda">
            <strong>{accepted ? "No sessions in this plan" : "No times fit"}</strong>
            <span>
              {accepted
                ? "Use Add a session to pick a time."
                : "Try widening your planning hours or loosening your weather limits."}
            </span>
          </div>
        )}
        <section className="approval">
          {pending && sessions.length > 0 && (
            <PrimaryButton icon="418aa.svg" onClick={onAccept} disabled={busy}>
              {plan.status === "proposed" ? "Accept updated plan" : "Accept plan"}
            </PrimaryButton>
          )}
          {calendarExport}
          <div>
            <button onClick={() => go("plan")}>Adjust goal</button>
            <button onClick={() => go("today")}>{pending ? "Decide later" : "Back to today"}</button>
          </div>
          <small>
            {pending ? "Your saved plan won’t change until you accept." : "Lock a session to keep it when the forecast updates."}
          </small>
        </section>
      </main>
      <BottomNav screen="review" go={go} />
    </>
  );
}

// ── You: location, limits, preferences (user flow steps 1 & 4) ────────────

function Setting({
  title,
  subtitle,
  children,
}: {
  title: string;
  subtitle?: string;
  children?: React.ReactNode;
}) {
  return (
    <div className="setting">
      <div>
        <strong>{title}</strong>
        {subtitle && <span>{subtitle}</span>}
      </div>
      {children}
    </div>
  );
}

type PreferenceDraft = {
  rain: number;
  comfort: string; // "min-max" °C
  wind: number;
  preferredTime: TimeOfDay | "any";
  daylight: boolean;
  gap: number;
  prep: number;
  travel: number;
  planningHours: string;
};

function You({
  go,
  displayName,
  email,
  locations,
  location,
  setLocationId,
  onPickLocation,
  unit,
  setUnit,
  forecastAlerts,
  setForecastAlerts,
  prefs,
  goal,
  rules,
  onSave,
  onSignOut,
  onRename,
  calendar,
  privacy,
}: {
  go: Go;
  displayName: string;
  email: string;
  locations: Location[];
  location: Location | null;
  setLocationId: (id: number) => void;
  onPickLocation: (r: LocationResult) => void;
  unit: Unit;
  setUnit: (unit: Unit) => void;
  forecastAlerts: boolean;
  setForecastAlerts: (alerts: boolean) => void;
  prefs: Prefs | null;
  goal: Goal | null;
  rules: AvailabilityRule[];
  onSave: (draft: PreferenceDraft) => Promise<boolean>;
  onSignOut: () => void;
  onRename: (name: string) => Promise<boolean | undefined>;
  calendar: React.ReactNode;
  privacy?: React.ReactNode;
}) {
  const initial = useMemo<PreferenceDraft>(
    () => ({
      rain: prefs?.limits.max_rain_chance ?? 40,
      comfort: prefs ? `${prefs.preferred.ideal_temp_min_c}-${prefs.preferred.ideal_temp_max_c}` : "10-20",
      wind: prefs?.limits.max_wind_kph ?? 30,
      preferredTime: prefs?.preferred.preferred_times[0] ?? "any",
      daylight: prefs?.limits.require_daylight ?? true,
      gap: goal?.min_gap_minutes ?? 0,
      prep: goal?.prep_minutes ?? 0,
      travel: goal?.travel_minutes ?? 0,
      planningHours: hoursFromRules(rules),
    }),
    [prefs, goal, rules],
  );
  const [draft, setDraft] = useState(initial);
  const [saved, setSaved] = useState(false);
  const [editingName, setEditingName] = useState<string | null>(null);
  const saveName = async (event: FormEvent) => {
    event.preventDefault();
    if (editingName !== null && editingName.trim() && (await onRename(editingName))) setEditingName(null);
  };
  useEffect(() => setDraft(initial), [initial]);
  const update = (patch: Partial<PreferenceDraft>) => {
    setDraft((d) => ({ ...d, ...patch }));
    setSaved(false);
  };
  const comfortOptions = COMFORT_RANGES.map(([a, b]) => `${a}-${b}`);
  if (!comfortOptions.includes(draft.comfort)) comfortOptions.unshift(draft.comfort);
  const initials =
    displayName
      .split(/\s+/)
      .map((p) => p[0])
      .join("")
      .slice(0, 2)
      .toUpperCase() || "?";

  return (
    <>
      <main className="page you-page">
        <TopContext title="Your Sunpocket" onBack={() => go("today")} action={<span />} />
        <h1>Account &amp; preferences</h1>
        <section className="identity">
          <span>{initials}</span>
          {editingName === null ? (
            <>
              <div>
                <strong>{displayName}</strong>
                <small>{email}</small>
              </div>
              <button onClick={() => setEditingName(displayName)}>Edit</button>
            </>
          ) : (
            <form className="identity-edit" onSubmit={saveName}>
              <input
                aria-label="Your name"
                value={editingName}
                maxLength={120}
                autoFocus
                onChange={(e) => setEditingName(e.target.value)}
              />
              <button type="submit" disabled={!editingName.trim()}>
                Save
              </button>
              <button type="button" onClick={() => setEditingName(null)}>
                Cancel
              </button>
            </form>
          )}
        </section>
        <section className="settings-section">
          <h2>Home base</h2>
          <Setting title="Location" subtitle="Used for your forecast and plans">
            {locations.length > 0 && (
              <select
                className="setting-select"
                value={location?.id ?? ""}
                onChange={(event) => setLocationId(Number(event.target.value))}
                aria-label="Home location"
              >
                {locations.map((l) => (
                  <option key={l.id} value={l.id}>
                    {[l.name, l.region].filter(Boolean).join(", ")}
                  </option>
                ))}
              </select>
            )}
          </Setting>
          <LocationSearch
            onPick={onPickLocation}
            placeholder={locations.length ? "Add another location" : "Search for your city"}
          />
          <Setting title="Temperature">
            <select
              className="setting-select"
              value={unit}
              onChange={(event) => setUnit(event.target.value as Unit)}
              aria-label="Temperature unit"
            >
              <option value="C">Celsius · °C</option>
              <option value="F">Fahrenheit · °F</option>
            </select>
          </Setting>
        </section>
        <section className="weather-preferences">
          <h2>
            <Icon src="fa37e.svg" size={18} />
            Your kind of weather
          </h2>
          <Setting title="Skip sessions when rain is above">
            <select
              className="setting-select"
              value={draft.rain}
              onChange={(event) => update({ rain: Number(event.target.value) })}
              aria-label="Rain limit"
            >
              {[20, 40, 60, 90].map((v) => (
                <option key={v} value={v}>
                  {v}% chance
                </option>
              ))}
            </select>
          </Setting>
          <Setting title="Skip sessions when wind is above">
            <select
              className="setting-select"
              value={draft.wind}
              onChange={(event) => update({ wind: Number(event.target.value) })}
              aria-label="Wind limit"
            >
              {[20, 30, 40, 60].map((v) => (
                <option key={v} value={v}>
                  {v} kph
                </option>
              ))}
            </select>
          </Setting>
          <Setting title="Comfortable temperature" subtitle="Preferred, not required">
            <select
              className="setting-select"
              value={draft.comfort}
              onChange={(event) => update({ comfort: event.target.value })}
              aria-label="Comfortable temperature range"
            >
              {comfortOptions.map((v) => {
                const [a, b] = v.split("-").map(Number);
                return (
                  <option key={v} value={v}>
                    {rangeLabel(a, b, unit)}
                  </option>
                );
              })}
            </select>
          </Setting>
          <Setting title="Favorite time of day" subtitle="Preferred, not required">
            <select
              className="setting-select"
              value={draft.preferredTime}
              onChange={(event) => update({ preferredTime: event.target.value as PreferenceDraft["preferredTime"] })}
              aria-label="Preferred time of day"
            >
              <option value="any">Any time</option>
              <option value="morning">Morning</option>
              <option value="midday">Midday</option>
              <option value="afternoon">Afternoon</option>
              <option value="evening">Evening</option>
            </select>
          </Setting>
          <Setting title="Daylight only" subtitle="Between sunrise and sunset">
            <Toggle checked={draft.daylight} onChange={(v) => update({ daylight: v })} label="Daylight only" />
          </Setting>
          <Setting title="Forecast alerts" subtitle="When weather affects your plan">
            <Toggle checked={forecastAlerts} onChange={setForecastAlerts} label="Forecast alerts" />
          </Setting>
        </section>
        <section className="settings-section">
          <h2>A little room to move</h2>
          <Setting title="Planning hours" subtitle="When activities can be scheduled, every day">
            <select
              className="setting-select"
              value={draft.planningHours}
              onChange={(event) => update({ planningHours: event.target.value })}
              aria-label="Planning hours"
            >
              {draft.planningHours === "Custom" && <option>Custom</option>}
              {Object.keys(PLANNING_HOURS).map((h) => (
                <option key={h}>{h}</option>
              ))}
            </select>
          </Setting>
          <Setting title="Getting ready" subtitle="Time before you head out">
            <select
              className="setting-select"
              value={draft.prep}
              onChange={(event) => update({ prep: Number(event.target.value) })}
              aria-label="Getting ready time"
            >
              {[0, 5, 10, 15, 30].map((v) => (
                <option key={v} value={v}>
                  {v === 0 ? "None" : `${v} minutes`}
                </option>
              ))}
            </select>
          </Setting>
          <Setting title="Travel time" subtitle="Each way, to your activity">
            <select
              className="setting-select"
              value={draft.travel}
              onChange={(event) => update({ travel: Number(event.target.value) })}
              aria-label="Travel time each way"
            >
              {[0, 5, 10, 15, 20, 30, 45].map((v) => (
                <option key={v} value={v}>
                  {v === 0 ? "None" : `${v} minutes`}
                </option>
              ))}
            </select>
          </Setting>
          <Setting title="Recovery between sessions" subtitle="For your first activity; set others on the Plan tab">
            <select
              className="setting-select"
              value={draft.gap}
              onChange={(event) => update({ gap: Number(event.target.value) })}
              aria-label="Recovery between sessions"
            >
              {[0, 60, 240, 720].map((v) => (
                <option key={v} value={v}>
                  {v === 0 ? "No minimum" : v < 60 ? `${v} minutes` : `${v / 60} hours`}
                </option>
              ))}
            </select>
          </Setting>
        </section>
        <div className="save-preferences">
          <PrimaryButton
            disabled={!location}
            onClick={async () => setSaved(await onSave(draft))}
          >
            {saved ? "Preferences saved" : "Save preferences"}
          </PrimaryButton>
          <small>
            {location ? "Sunpocket always asks before changing your schedule." : "Add a location to save weather preferences."}
          </small>
        </div>
        {calendar}
        {privacy}
        <div className="account-actions">
          <button onClick={() => go("assistant")}>Ask the assistant</button>
          <button onClick={onSignOut}>Sign out</button>
        </div>
      </main>
      <BottomNav screen="you" go={go} />
    </>
  );
}

// ── Google Calendar settings ───────────────────────────────────────────────

function CalendarSettings({
  status,
  onConnect,
  onSync,
  onDisconnect,
}: {
  status: CalendarStatus | null;
  onConnect: (write: boolean) => void;
  onSync: () => void;
  onDisconnect: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  if (!status) return null;
  const lastSync = status.last_sync_at
    ? new Date(status.last_sync_at).toLocaleString("en-US", { weekday: "short", hour: "numeric", minute: "2-digit" })
    : "never";
  return (
    <section className="settings-section">
      <h2>Google Calendar</h2>
      {!status.configured ? (
        <Setting title="Not available" subtitle="Google Calendar isn't set up on this server yet: it needs GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET (on Railway, in the api service's Variables). Manual availability and .ics export still work." />
      ) : !status.connected ? (
        <Setting title="Not connected" subtitle="Sunpocket reads only when you're busy, never event details.">
          <button className="text-button" onClick={() => onConnect(false)}>
            Connect
          </button>
        </Setting>
      ) : (
        <>
          <Setting
            title={status.status === "reauth_required" ? "Reconnect needed" : "Connected"}
            subtitle={
              status.status === "reauth_required"
                ? "Google access expired or was revoked."
                : `Busy times last synced: ${lastSync}${status.last_error ? ` · ${status.last_error}` : ""}`
            }
          >
            {status.status === "reauth_required" ? (
              <button className="text-button" onClick={() => onConnect(status.can_write_events)}>
                Reconnect
              </button>
            ) : (
              <button className="text-button" onClick={onSync}>
                Sync now
              </button>
            )}
          </Setting>
          <Setting
            title="Add sessions to your calendar"
            subtitle={status.can_write_events ? "Allowed. Sunpocket only edits events it created." : "Needs one more permission from Google."}
          >
            {!status.can_write_events && (
              <button className="text-button" onClick={() => onConnect(true)}>
                Allow
              </button>
            )}
          </Setting>
          {confirming ? (
            <div className="delete-confirm" role="group" aria-label="Confirm disconnecting Google Calendar">
              <p>Disconnect Google Calendar? Sunpocket deletes its stored access and busy times.</p>
              <div>
                <button type="button" onClick={() => setConfirming(false)} autoFocus>
                  Cancel
                </button>
                <button type="button" className="danger" onClick={onDisconnect}>
                  Disconnect
                </button>
              </div>
            </div>
          ) : (
            <button className="text-button calendar-disconnect" onClick={() => setConfirming(true)}>
              Disconnect Google Calendar
            </button>
          )}
        </>
      )}
    </section>
  );
}

// ── Assistant ──────────────────────────────────────────────────────────────

const ASSISTANT_SUGGESTIONS = [
  "Plan two tennis sessions and three runs this week.",
  "Will it rain during my next session?",
  "Why did you pick these times?",
  "Move my next session to a warmer time.",
];

type ChatEntry = { role: "user" | "model"; text: string; reply?: ChatReply };

const TOOL_LABELS: Record<string, string> = {
  get_weather_forecast: "forecast",
  get_radar_nowcast: "radar",
  get_weather_alerts: "weather alerts",
  get_user_preferences: "your preferences",
  get_calendar_availability: "your availability",
  get_exercise_goals: "your goals",
  generate_candidates: "open windows",
  rank_candidates: "ranking",
  optimize_schedule: "optimizer",
  evaluate_schedule_risk: "risk check",
  generate_alternative_schedules: "alternatives",
  explain_recommendation: "explanation",
  propose_schedule_change: "proposal",
  record_user_feedback: "feedback",
};

function ProposalCard({ proposal, onDecide }: { proposal: Proposal; onDecide: (id: number, confirm: boolean) => Promise<Proposal | undefined> }) {
  const [current, setCurrent] = useState(proposal);
  const [working, setWorking] = useState(false);
  const decide = async (confirm: boolean) => {
    setWorking(true);
    const updated = await onDecide(current.id, confirm);
    if (updated) setCurrent(updated);
    setWorking(false);
  };
  return (
    <div className="proposal-card">
      <strong>Proposed change</strong>
      <p>{current.summary}</p>
      {current.status === "pending" ? (
        <div>
          <button onClick={() => decide(false)} disabled={working}>
            Not now
          </button>
          <button className="confirm" onClick={() => decide(true)} disabled={working}>
            {working ? "Applying…" : "Confirm"}
          </button>
        </div>
      ) : (
        <span className={`proposal-status ${current.status}`}>
          {current.status === "applied" ? "Applied" : current.status === "rejected" ? "Dismissed" : current.status}
        </span>
      )}
    </div>
  );
}

function AssistantScreen({
  go,
  available,
  onSend,
  onDecide,
}: {
  go: Go;
  available: boolean | null;
  onSend: (messages: ChatMessage[]) => Promise<ChatReply | undefined>;
  onDecide: (id: number, confirm: boolean) => Promise<Proposal | undefined>;
}) {
  const [entries, setEntries] = useState<ChatEntry[]>([]);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // Block body on purpose: newer browsers return a Promise from scrollIntoView, and React
    // treats any returned value as a cleanup function.
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [entries]);

  const send = async (text: string) => {
    const message = text.trim();
    if (!message || sending) return;
    const next: ChatEntry[] = [...entries, { role: "user", text: message }];
    setEntries(next);
    setDraft("");
    setSending(true);
    const history = next.slice(-12).map(({ role, text }) => ({ role, text }));
    const reply = await onSend(history);
    setSending(false);
    if (reply) setEntries([...next, { role: "model", text: reply.reply || "(no answer)", reply }]);
    else setEntries(next);
  };

  return (
    <>
      <main className="page assistant-page">
        <TopContext title="Assistant" onBack={() => go("today")} action={<span />} />
        <section className="page-intro">
          <h1>Ask about your week.</h1>
          <p>Answers come from your forecast, availability and the planner. Nothing changes until you confirm.</p>
        </section>
        {available === false && (
          <div className="empty-agenda">
            <strong>The assistant is unavailable</strong>
            <span>Planning, editing and calendar export still work from the other tabs.</span>
          </div>
        )}
        <section className="chat-log" aria-live="polite">
          {entries.length === 0 && available !== false && (
            <div className="chat-suggestions">
              {ASSISTANT_SUGGESTIONS.map((s) => (
                <button key={s} onClick={() => send(s)}>
                  {s}
                </button>
              ))}
            </div>
          )}
          {entries.map((e, i) => (
            <div key={i} className={`chat-msg ${e.role}`}>
              <p>{e.text}</p>
              {e.reply && e.reply.tool_calls.length > 0 && (
                <small className="chat-sources">
                  Checked: {[...new Set(e.reply.tool_calls.map((t) => TOOL_LABELS[t.tool] ?? t.tool))].join(", ")}
                </small>
              )}
              {e.reply?.proposals.map((p) => <ProposalCard key={p.id} proposal={p} onDecide={onDecide} />)}
            </div>
          ))}
          {sending && <div className="chat-msg model pending">Checking…</div>}
          <div ref={endRef} />
        </section>
        <form
          className="chat-input"
          onSubmit={(ev) => {
            ev.preventDefault();
            send(draft);
          }}
        >
          <input
            value={draft}
            onChange={(ev) => setDraft(ev.target.value)}
            placeholder="Ask about weather, times or changes"
            aria-label="Message the assistant"
            disabled={available === false}
            maxLength={2000}
          />
          <button type="submit" disabled={!draft.trim() || sending || available === false}>
            Send
          </button>
        </form>
      </main>
      <BottomNav screen="assistant" go={go} />
    </>
  );
}

// ── App: state + backend wiring ────────────────────────────────────────────

export default function App() {
  // The signed-in session is the saved token; every request sends it and the server scopes all
  // data (locations, goals, plans, calendar) to that account.
  const [session, setSession] = useState<string | null>(getToken);
  const [screen, setScreen] = useState<Screen>(getToken() ? "today" : "signin");
  const [busy, setBusy] = useState<string | null>(null);
  const [calendarStatus, setCalendarStatus] = useState<CalendarStatus | null>(null);
  const [assistantAvailable, setAssistantAvailable] = useState<boolean | null>(null);
  const [error, setError] = useState<string | null>(null);

  const [unit, setUnitState] = useState<Unit>(readLocal("sunpocket.unit") === "F" ? "F" : "C");
  const [forecastAlerts, setForecastAlertsState] = useState(readLocal("sunpocket.alerts") !== "off");
  const [displayName, setDisplayName] = useState("");

  const [email, setEmail] = useState("");
  const [locations, setLocations] = useState<Location[]>([]);
  const [locationId, setLocationIdState] = useState<number | null>(null);
  const [forecast, setForecast] = useState<Forecast | null>(null);
  const [prefs, setPrefs] = useState<Prefs | null>(null);
  const [rules, setRules] = useState<AvailabilityRule[]>([]);
  const [commitments, setCommitments] = useState<AvailabilityException[]>([]);
  const [newCommitmentId, setNewCommitmentId] = useState<number | null>(null);
  const [lastDeleted, setLastDeleted] = useState<AvailabilityException | null>(null);

  // The undo offer disappears after a few seconds.
  useEffect(() => {
    if (!lastDeleted) return;
    const timer = window.setTimeout(() => setLastDeleted(null), 6000);
    return () => window.clearTimeout(timer);
  }, [lastDeleted]);
  const [goals, setGoals] = useState<Goal[]>([]);
  const goal = goals[0] ?? null; // primary goal (first); every active goal is planned jointly
  const setGoal = (g: Goal | null) => setGoals((gs) => (g ? [g, ...gs.filter((x) => x.id !== g.id)] : []));
  const [catalog, setCatalog] = useState<ActivityInfo[]>([]);
  const [timelineKey, setTimelineKey] = useState(0);
  const [acceptedPlan, setAcceptedPlan] = useState<Plan | null>(null);
  const [pendingPlan, setPendingPlan] = useState<Plan | null>(null);
  const [reviewPlan, setReviewPlan] = useState<Plan | null>(null);
  const [scheduleReveal, setScheduleReveal] = useState(0);
  const [insightsTab, setInsightsTab] = useState<InsightsTab>("calendar");

  const location = locations.find((l) => l.id === locationId) ?? null;

  const go = useCallback((next: Screen) => {
    setScreen(next);
    window.scrollTo({ top: 0, behavior: "smooth" });
  }, []);

  /** Run an API action with a status message; returns undefined on failure. */
  const run = useCallback(async <T,>(label: string | null, action: () => Promise<T>) => {
    if (label) setBusy(label);
    setError(null);
    try {
      return await action();
    } catch (err) {
      setError(err instanceof ApiError || err instanceof Error ? err.message : "Something went wrong");
      return undefined;
    } finally {
      if (label) setBusy(null);
    }
  }, []);

  const setUnit = (u: Unit) => {
    setUnitState(u);
    writeLocal("sunpocket.unit", u);
  };
  const setForecastAlerts = (on: boolean) => {
    setForecastAlertsState(on);
    writeLocal("sunpocket.alerts", on ? "on" : "off");
  };
  const setLocationId = (id: number) => {
    setLocationIdState(id);
    writeLocal("sunpocket.locationId", String(id));
  };

  // Bootstrap after sign-in: user, locations, availability, goal, plans.
  const bootstrapped = useRef<string | null>(null);
  useEffect(() => {
    if (!session || bootstrapped.current === session) return;
    bootstrapped.current = session;
    api.calendarStatus().then(setCalendarStatus).catch(() => setCalendarStatus(null));
    api.assistantStatus().then((s) => setAssistantAvailable(s.available)).catch(() => setAssistantAvailable(false));
    run("Loading your plan…", async () => {
      const health = await api.health();
      if (!health.weather_configured) setError("The server has no WEATHERAPI_KEY set (backend/.env).");
      let me = await api.me();
      if (!me.email && me.auth_subject.includes("@")) me = await api.updateMe({ email: me.auth_subject });
      setEmail(me.email ?? me.auth_subject);
      // A name saved in this browser by an older version moves to the account once.
      const legacyName = readLocal("sunpocket.name");
      if (!me.display_name && legacyName) me = await api.updateMe({ display_name: legacyName });
      writeLocal("sunpocket.name", null);
      setDisplayName(me.display_name ?? "");
      const [locs, availability, goals, accepted, drafts, proposed] = await Promise.all([
        api.locations(),
        api.availability(),
        api.goals(),
        api.plans("accepted"),
        api.plans("draft"),
        api.plans("proposed"),
      ]);
      setLocations(locs);
      const savedId = Number(readLocal("sunpocket.locationId"));
      setLocationIdState(locs.find((l) => l.id === savedId)?.id ?? locs[0]?.id ?? null);

      setRules(
        availability.rules.length ? availability.rules : await api.replaceRules(rulesFor("7 AM–7 PM")),
      );
      setCommitments(availability.exceptions);
      setGoals(goals.length ? goals : [await api.createGoal(DEFAULT_GOAL)]);
      api.activities().then(setCatalog).catch(() => setCatalog([]));

      const latest = (plans: Plan[]) => (plans.length ? plans[0] : null);
      const acceptedLatest = latest(accepted);
      setAcceptedPlan(acceptedLatest ? await api.plan(acceptedLatest.id) : null);
      const pending = latest([...proposed, ...drafts].sort((a, b) => b.created_at.localeCompare(a.created_at)));
      setPendingPlan(pending);
    });
  }, [session, run]);

  // Forecast + preferences follow the selected location.
  useEffect(() => {
    if (!session || locationId === null) {
      setForecast(null);
      setPrefs(null);
      return;
    }
    let cancelled = false;
    run(null, async () => {
      const [fc, pr] = await Promise.all([api.forecast(locationId), api.preferences(locationId)]);
      if (cancelled) return;
      setForecast(fc);
      setPrefs({ limits: pr.limits, preferred: pr.preferred });
    });
    return () => {
      cancelled = true;
    };
  }, [session, locationId, run]);

  // ── Actions ──

  /** Every way of signing in ends here: same session token, then the dashboard. */
  const finishAuth = (result: AuthResult, fallbackEmail = "") => {
    setToken(result.token);
    writeLocal("sunpocket.userId", null); // pre-password identity, no longer used
    setEmail(result.user.email ?? fallbackEmail);
    setDisplayName(result.user.display_name ?? "");
    setSession(result.token);
    go("today");
  };

  const signIn = async (rawEmail: string, password: string, name?: string, isNew?: boolean) => {
    const email = rawEmail.trim().toLowerCase();
    if (!email || !password) return;
    const result = await run(isNew ? "Creating your account…" : "Signing in…", () =>
      isNew ? api.register(email, password, name?.trim() || undefined) : api.login(email, password),
    );
    if (!result) return; // the error banner says why
    finishAuth(result, email);
  };

  // ── Sign in with Google ──
  const [googleEnabled, setGoogleEnabled] = useState<boolean | null>(null);
  const [googleStartUrl, setGoogleStartUrl] = useState<string | null>(null);
  const [googleOpening, setGoogleOpening] = useState(false);
  const [googleLink, setGoogleLink] = useState<GoogleLinkRequest | null>(null);

  useEffect(() => {
    if (session) return;
    api
      .googleConfig()
      .then((c) => {
        setGoogleEnabled(c.enabled);
        setGoogleStartUrl(c.start_url);
      })
      .catch(() => setGoogleEnabled(false));
  }, [session]);

  // Coming back with the browser's Back button from Google's page: the button works again.
  useEffect(() => {
    const reset = () => setGoogleOpening(false);
    window.addEventListener("pageshow", reset);
    return () => window.removeEventListener("pageshow", reset);
  }, []);

  const startGoogle = () => {
    if (!googleEnabled || !googleStartUrl) {
      setError(GOOGLE_ERRORS.not_configured);
      return;
    }
    setError(null);
    setGoogleOpening(true);
    const params = new URLSearchParams({
      client_key: newGoogleClientKey(),
      tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    });
    window.location.assign(`${googleStartUrl}?${params}`);
  };

  // Google sends the browser back to /#google_code=… (or #google_error=…). The fragment never
  // reaches a server; it's removed from the address bar straight away.
  useEffect(() => {
    const params = new URLSearchParams(window.location.hash.slice(1));
    const code = params.get("google_code");
    const failure = params.get("google_error");
    if (!code && !failure) return;
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
    if (failure) {
      clearGoogleClientKey();
      setError(GOOGLE_ERRORS[failure] ?? GOOGLE_ERRORS.invalid_request);
      return;
    }
    const clientKey = googleClientKey();
    if (!code || !clientKey) {
      setError("Google sign-in has to finish in the tab it started in. Please try again.");
      return;
    }
    run("Signing you in with Google…", () => api.googleComplete(code, clientKey)).then((r) => {
      if (!r) return clearGoogleClientKey(); // the error banner says why
      if (r.status === "signed_in") {
        clearGoogleClientKey();
        finishAuth(r);
      } else {
        setGoogleLink({ code, clientKey, email: r.email, googleName: r.google_name });
      }
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const endGoogleLink = (result?: AuthResult) => {
    setGoogleLink(null);
    clearGoogleClientKey();
    if (result) finishAuth(result);
  };
  const linkGoogle = async (password: string) => {
    if (!googleLink) return;
    const r = await run("Linking Google to your account…", () => api.googleLink(googleLink.code, googleLink.clientKey, password));
    if (r) endGoogleLink(r);
  };
  const separateGoogle = async () => {
    if (!googleLink) return;
    const r = await run("Setting up your new account…", () => api.googleSeparate(googleLink.code, googleLink.clientKey));
    if (r) endGoogleLink(r);
  };

  const google: GoogleAuth = { enabled: googleEnabled, opening: googleOpening, start: startGoogle };

  const clearUserState = useCallback(() => {
    setToken(null);
    setSession(null);
    bootstrapped.current = null;
    setEmail("");
    setDisplayName("");
    setLocations([]);
    setLocationIdState(null);
    setForecast(null);
    setPrefs(null);
    setGoals([]);
    setCatalog([]);
    setRules([]);
    setCommitments([]);
    setLastDeleted(null);
    setAcceptedPlan(null);
    setPendingPlan(null);
    setReviewPlan(null);
    setCalendarStatus(null);
    setScreen("signin");
  }, []);

  const signOut = () => {
    clearUserState();
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  // The server rejected the saved session (expired or signed out everywhere): back to sign-in.
  useEffect(() => {
    const onExpired = () => clearUserState();
    window.addEventListener(SESSION_EXPIRED_EVENT, onExpired);
    return () => window.removeEventListener(SESSION_EXPIRED_EVENT, onExpired);
  }, [clearUserState]);

  const rename = (name: string) =>
    run("Saving your name…", async () => {
      const me = await api.updateMe({ display_name: name.trim() });
      setDisplayName(me.display_name ?? "");
      return true;
    });

  const pickLocation = (result: LocationResult) =>
    run(`Adding ${result.name}…`, async () => {
      const created = await api.createLocation(result.weatherapi_id);
      setLocations((ls) => [...ls, created]);
      setLocationId(created.id);
    });

  const changeGoal = (patch: Partial<GoalInput>) => {
    if (goal) updateGoalById(goal.id, patch);
  };

  const updateGoalById = (id: number, patch: Partial<GoalInput>) => {
    setGoals((gs) => gs.map((g) => (g.id === id ? { ...g, ...patch } : g)));
    run(null, async () => {
      const updated = await api.patchGoal(id, patch);
      setGoals((gs) => gs.map((g) => (g.id === id ? updated : g)));
    });
  };

  const createGoal = async (body: GoalInput) => {
    await run("Adding activity…", async () => {
      const created = await api.createGoal(body);
      setGoals((gs) => [...gs, created]);
    });
  };

  const archiveGoal = async (id: number) => {
    await run(null, async () => {
      await api.archiveGoal(id);
      setGoals((gs) => gs.filter((g) => g.id !== id));
    });
  };

  const toggleExcluded = (id: number, excluded: boolean) => {
    setCommitments((cs) => cs.map((c) => (c.id === id ? { ...c, excluded } : c))); // optimistic
    return run(null, async () => {
      const updated = await api.setExcluded(id, excluded);
      setCommitments((cs) => cs.map((c) => (c.id === id ? updated : c)));
      setTimelineKey((k) => k + 1);
    });
  };

  const afterCalendarSync = async (result: SyncResult) => {
    const [availability, status] = await Promise.all([api.availability(), api.calendarStatus()]);
    setCommitments(availability.exceptions);
    setCalendarStatus(status);
    setTimelineKey((k) => k + 1);
    const proposed = result.replans.find((r) => r.decision === "proposed" && r.proposed_plan_id);
    if (proposed?.proposed_plan_id) setPendingPlan(await api.plan(proposed.proposed_plan_id));
  };

  const addCommitment = () =>
    run(null, async () => {
      const created = await api.addException({
        date: todayIn(location?.timezone),
        start_local: "17:00",
        end_local: "18:00",
        kind: "blocked",
        note: "New commitment",
      });
      setCommitments((cs) => [...cs, created]);
      setNewCommitmentId(created.id);
    });

  const saveCommitment = async (id: number, body: ExceptionInput) => {
    const updated = await run(null, () => api.updateException(id, body));
    if (!updated) return false;
    setCommitments((cs) => cs.map((c) => (c.id === id ? updated : c)));
    return true;
  };

  const deleteCommitment = async (id: number) => {
    const removed = commitments.find((c) => c.id === id);
    const ok = await run(null, async () => {
      await api.deleteException(id);
      setCommitments((cs) => cs.filter((c) => c.id !== id));
      return true;
    });
    if (ok && removed) setLastDeleted(removed);
    return ok ?? false;
  };

  const undoDelete = () => {
    if (!lastDeleted) return;
    const { id: _id, ...body } = lastDeleted;
    setLastDeleted(null);
    run(null, async () => {
      const restored = await api.addException(body);
      setCommitments((cs) => [...cs, restored]);
    });
  };

  // Google OAuth sends the browser back to /?calendar=connected (or =error&reason=…).
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const result = params.get("calendar");
    if (!result) return;
    window.history.replaceState({}, "", window.location.pathname);
    if (result === "connected") {
      setBusy("Google Calendar connected. Importing your calendar…");
      api
        .calendarSync()
        .then((r) => afterCalendarSyncRef.current(r))
        .catch((err: unknown) => setError(err instanceof Error ? err.message : "Calendar sync failed"))
        .finally(() => setBusy(null));
    } else {
      setError(`Google Calendar wasn't connected: ${params.get("reason") ?? "unknown error"}`);
    }
  }, []);

  const connectCalendar = (write: boolean, importEvents = false) =>
    run("Opening Google…", async () => {
      const { authorization_url } = await api.calendarConnect(write, importEvents || !!calendarStatus?.can_import_events);
      window.location.assign(authorization_url);
    });

  const syncCalendar = () =>
    run("Syncing your calendar…", async () => {
      await afterCalendarSync(await api.calendarSync());
    });
  const afterCalendarSyncRef = useRef(afterCalendarSync);
  afterCalendarSyncRef.current = afterCalendarSync;

  const disconnectCalendar = () =>
    run("Disconnecting…", async () => {
      await api.calendarDisconnect();
      setCalendarStatus(await api.calendarStatus());
    });


  const reloadAfterChange = () =>
    run(null, async () => {
      const [accepted, goals] = await Promise.all([api.plans("accepted"), api.goals()]);
      setAcceptedPlan(accepted[0] ? await api.plan(accepted[0].id) : null);
      setGoals(goals);
      setTimelineKey((k) => k + 1);
      if (locationId !== null) {
        const pr = await api.preferences(locationId);
        setPrefs({ limits: pr.limits, preferred: pr.preferred });
      }
    });

  const sendChat = (messages: ChatMessage[]) => run(null, () => api.assistantChat(messages));

  const decideProposal = async (id: number, confirm: boolean) => {
    const updated = await run(confirm ? "Applying change…" : null, () =>
      confirm ? api.confirmProposal(id) : api.rejectProposal(id),
    );
    if (updated?.status === "applied") reloadAfterChange();
    return updated;
  };

  const openPlan = (plan: Plan) => {
    setReviewPlan(plan);
    go("review");
  };

  /** Show a plan in Your schedule on the Plan page (no edit mode). It also becomes the plan Insights shows. */
  const showSchedule = (plan?: Plan | null) => {
    if (plan) setReviewPlan(plan);
    setScreen("plan");
    setScheduleReveal((k) => k + 1);
  };

  const generate = () => {
    if (!location || !goal) {
      setError("Choose a location first.");
      return;
    }
    run(goals.length > 1 ? "Planning all your activities together…" : "Finding your best times…", async () => {
      const plan = await api.generatePlan(location.id, goal.id, goals.slice(1).map((g) => g.id));
      setTimelineKey((k) => k + 1);
      setPendingPlan(plan);
      showSchedule(plan);
    });
  };

  const refresh = () => {
    if (!acceptedPlan) return;
    run("Checking the latest forecast…", async () => {
      const plan = await api.refreshPlan(acceptedPlan.id);
      setPendingPlan(plan);
      if (location) setForecast(await api.forecast(location.id));
      showSchedule(plan);
    });
  };

  /** Accept from Review (goes back to Today) or from Your schedule (stays on the Plan page). */
  const accept = (target: Plan | null = reviewPlan, stay = false) => {
    if (!target || busy) return;
    run("Saving your plan…", async () => {
      const plan = await api.acceptPlan(target.id);
      setAcceptedPlan(plan);
      setTimelineKey((k) => k + 1);
      setPendingPlan(null);
      setReviewPlan(stay ? plan : null);
      if (!stay) go("today");
    });
  };

  // Functional updates: a late response only replaces the plan it belongs to.
  const applyPlanUpdate = (plan: Plan) => {
    const same = (current: Plan | null) => (current?.id === plan.id ? plan : current);
    setReviewPlan(same);
    setAcceptedPlan(same);
    setPendingPlan(same);
    setTimelineKey((k) => k + 1); // Today's timeline and Insights' week view reload
  };

  const swapSession = async (sessionId: number, candidateId: number, override = false) =>
    (await run("Moving session…", async () => {
      applyPlanUpdate(await api.updateSession(sessionId, { candidate_id: candidateId, override }));
      return true;
    })) ?? false;

  const addRun = async (planId: number, candidateId: number, override = false) =>
    (await run("Adding session…", async () => {
      applyPlanUpdate(await api.addSession(planId, candidateId, override));
      return true;
    })) ?? false;

  /** Keep the user's picks (locked) and let the optimizer re-plan the rest; shown as a proposal. */
  const replanRest = (plan: Plan) =>
    run("Re-planning the rest of your week around your picks…", async () => {
      const proposed = await api.refreshPlan(plan.id);
      setPendingPlan(proposed);
      setTimelineKey((k) => k + 1);
      openPlan(proposed);
    });

  const exportPanel = (plan: Plan | null) =>
    plan && (
      <GoogleExportPanel
        plan={plan}
        status={calendarStatus}
        onConnect={connectCalendar}
        onIcs={() => downloadIcs(plan.id)}
        onExported={() => api.calendarStatus().then(setCalendarStatus).catch(() => undefined)}
      />
    );

  const removeRun = async (sessionId: number) =>
    (await run("Removing session…", async () => {
      applyPlanUpdate(await api.deleteSession(sessionId));
      return true;
    })) ?? false;

  const lockSession = (sessionId: number, locked: boolean) =>
    run("Updating…", async () => applyPlanUpdate(await api.updateSession(sessionId, { locked })));

  const sendFeedback = (candidateId: number, rating: number) =>
    run(null, () => api.feedback(candidateId, rating));

  const savePreferences = async (draft: PreferenceDraft) => {
    if (!location || !prefs || !goal) return false;
    const [min, max] = draft.comfort.split("-").map(Number);
    const result = await run("Saving preferences…", async () => {
      const saved = await api.savePreferences(location.id, {
        limits: {
          ...prefs.limits,
          max_rain_chance: draft.rain,
          max_wind_kph: draft.wind,
          require_daylight: draft.daylight,
        },
        preferred: {
          ...prefs.preferred,
          ideal_temp_min_c: min,
          ideal_temp_max_c: max,
          preferred_times: draft.preferredTime === "any" ? [] : [draft.preferredTime],
        },
      });
      setPrefs({ limits: saved.limits, preferred: saved.preferred });
      if (draft.planningHours !== "Custom" && draft.planningHours !== hoursFromRules(rules)) {
        setRules(await api.replaceRules(rulesFor(draft.planningHours)));
      }
      if (
        draft.gap !== goal.min_gap_minutes ||
        draft.prep !== (goal.prep_minutes ?? 0) ||
        draft.travel !== (goal.travel_minutes ?? 0)
      ) {
        const { id, active: _active, ...body } = goal;
        setGoal(
          await api.updateGoal(id, {
            ...body,
            min_gap_minutes: draft.gap,
            prep_minutes: draft.prep,
            travel_minutes: draft.travel,
          }),
        );
      }
      return true;
    });
    return result ?? false;
  };

  return (
    <div className="app-shell">
      <StatusBanner busy={busy} error={error} onDismiss={() => setError(null)} />
      {lastDeleted && screen === "plan" && !busy && !error && (
        <div className="status-banner" role="status">
          <span>Deleted {lastDeleted.note?.trim() || "commitment"}</span>
          <button className="undo" onClick={undoDelete}>
            Undo
          </button>
        </div>
      )}
      {googleLink && !session ? (
        <GoogleLinkScreen
          request={googleLink}
          busy={busy !== null}
          onLink={linkGoogle}
          onSeparate={separateGoogle}
          onCancel={() => endGoogleLink()}
        />
      ) : (
        <>
          {screen === "signin" && <SignIn go={go} onSignIn={signIn} busy={busy !== null} google={google} />}
          {screen === "signup" && <SignUp go={go} onSignIn={signIn} busy={busy !== null} google={google} />}
        </>
      )}
      {screen === "today" && (
        <Today
          go={go}
          location={location}
          forecast={forecast}
          unit={unit}
          acceptedPlan={acceptedPlan}
          pendingPlan={pendingPlan}
          goal={goal}
          onPickLocation={pickLocation}
          onGenerate={generate}
          onRefresh={refresh}
          onOpenPlan={showSchedule}
          top={
            <>
              <CompletionPrompt plan={acceptedPlan} onDone={reloadAfterChange} />
              <TodayTimeline
                refreshKey={`${timelineKey}-${acceptedPlan?.id}-${pendingPlan?.id}`}
                onOpenPlan={(id) => run(null, async () => showSchedule(await api.plan(id)))}
              />
            </>
          }
        />
      )}
      {screen === "radar" && (
        <>
          <RadarScreen locationId={location?.id ?? null} locationName={location?.name ?? ""} />
          <div className="ins-weather-link">
            <button className="text-button" onClick={() => go("weather")}>
              Hourly forecast →
            </button>
          </div>
          <BottomNav screen="radar" go={go} />
        </>
      )}
      {screen === "insights" && (
        <>
          <InsightsScreen
            plan={reviewPlan && reviewPlan.status !== "superseded" ? reviewPlan : acceptedPlan ?? pendingPlan}
            locationId={location?.id ?? null}
            goalId={goal?.id ?? null}
            activity={goal?.activity ?? "run"}
            tab={insightsTab}
            setTab={setInsightsTab}
            onOpenPlan={(p) => {
              // Adopted alternatives and risk re-plans are proposals: show them in Your schedule.
              if (p.status === "draft" || p.status === "proposed") setPendingPlan(p);
              setTimelineKey((k) => k + 1);
              showSchedule(p);
            }}
            exportPanel={exportPanel(acceptedPlan)}
          />
          <BottomNav screen="insights" go={go} />
        </>
      )}
      {screen === "plan" && (
        <PlanScreen
          go={go}
          location={location}
          forecast={forecast}
          unit={unit}
          goal={goal}
          goals={goals}
          catalog={catalog}
          locations={locations}
          onUpdateGoal={updateGoalById}
          onCreateGoal={createGoal}
          onArchiveGoal={archiveGoal}
          calendarPanel={
            <CalendarImportPanel status={calendarStatus} onConnect={(imp) => connectCalendar(false, imp)} onSynced={afterCalendarSync} />
          }
          onToggleExcluded={toggleExcluded}
          commitments={commitments}
          newCommitmentId={newCommitmentId}
          onGoalChange={changeGoal}
          onAddCommitment={addCommitment}
          onSaveCommitment={saveCommitment}
          onDeleteCommitment={deleteCommitment}
          onGenerate={generate}
          schedule={
            <YourSchedule
              acceptedPlan={acceptedPlan}
              pendingPlan={pendingPlan}
              focusId={reviewPlan?.id ?? null}
              revealKey={scheduleReveal}
              unit={unit}
              busy={busy !== null}
              canGenerate={!!location && !!goal}
              onFocus={setReviewPlan}
              onAccept={(p) => accept(p, true)}
              onSwap={swapSession}
              onLock={lockSession}
              onRemove={removeRun}
              onOpenDetails={openPlan}
              exportPanel={exportPanel}
            />
          }
        />
      )}
      {screen === "review" && (
        <Review
          go={go}
          plan={reviewPlan}
          unit={unit}
          busy={busy !== null}
          onAccept={() => accept()}
          onSwap={swapSession}
          onLock={lockSession}
          onAdd={addRun}
          onRemove={removeRun}
          onFeedback={sendFeedback}
          onReplan={replanRest}
          calendarExport={reviewPlan && reviewPlan.sessions.length > 0 ? exportPanel(reviewPlan) : null}
        />
      )}
      {screen === "weather" && (
        <Weather
          go={go}
          locations={locations}
          location={location}
          setLocationId={setLocationId}
          forecast={forecast}
          unit={unit}
          setUnit={setUnit}
          prefs={prefs}
          acceptedPlan={acceptedPlan}
          forecastAlerts={forecastAlerts}
        />
      )}
      {screen === "you" && (
        <You
          go={go}
          displayName={displayName || email.split("@")[0] || "You"}
          email={email}
          locations={locations}
          location={location}
          setLocationId={setLocationId}
          onPickLocation={pickLocation}
          unit={unit}
          setUnit={setUnit}
          forecastAlerts={forecastAlerts}
          setForecastAlerts={setForecastAlerts}
          prefs={prefs}
          goal={goal}
          rules={rules}
          onSave={savePreferences}
          onSignOut={signOut}
          onRename={rename}
          privacy={
            <PrivacySettings
              goals={goals}
              catalog={catalog}
              calendarConnected={!!calendarStatus?.connected}
              onDisconnectCalendar={disconnectCalendar}
              signedInWithPassword={!!getToken()}
            />
          }
          calendar={
            <CalendarSettings
              status={calendarStatus}
              onConnect={connectCalendar}
              onSync={syncCalendar}
              onDisconnect={disconnectCalendar}
            />
          }
        />
      )}
      {screen === "assistant" && (
        <AssistantScreen go={go} available={assistantAvailable} onSend={sendChat} onDecide={decideProposal} />
      )}
    </div>
  );
}
