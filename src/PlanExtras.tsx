// Plan tab building blocks: multi-activity goals, Google Calendar import, imported commitments,
// and the unified Today timeline (commitments + planned activities from /api/timeline).

import { useEffect, useState } from "react";
import {
  api,
  type ActivityInfo,
  type AvailabilityException,
  type CalendarStatus,
  type Goal,
  type GoalInput,
  type Location,
  type SyncResult,
  type Timeline,
  type TimelineItem,
} from "./api";

const clockOf = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const dayOf = (iso: string) => new Date(iso).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
const PRIORITY = { 1: "Low", 2: "Normal", 3: "High" } as Record<number, string>;

export function activityName(g: Pick<Goal, "activity" | "label" | "activity_label">, catalog: ActivityInfo[]) {
  return g.label || g.activity_label || catalog.find((a) => a.key === g.activity)?.label || g.activity;
}

// ── Goals ──────────────────────────────────────────────────────────────────

export function GoalsEditor({
  goals,
  catalog,
  locations,
  onUpdate,
  onCreate,
  onArchive,
}: {
  goals: Goal[];
  catalog: ActivityInfo[];
  locations: Location[];
  onUpdate: (id: number, patch: Partial<GoalInput>) => void;
  onCreate: (body: GoalInput) => Promise<void>;
  onArchive: (id: number) => Promise<void>;
}) {
  const [adding, setAdding] = useState(false);
  const [custom, setCustom] = useState("");
  const [confirm, setConfirm] = useState<number | null>(null);
  const add = async (key: string) => {
    const info = catalog.find((a) => a.key === key);
    await onCreate({
      activity: key,
      duration_minutes: info?.default_duration_minutes ?? 60,
      sessions_per_week: info?.default_sessions_per_week ?? 2,
      separate_days: info?.default_separate_days ?? true, // custom activities: one per day unless changed
      min_gap_minutes: info?.default_recovery_minutes ?? 0,
      prep_minutes: 0,
      travel_minutes: 0,
      max_sessions_per_day: null,
      priority: 2,
    });
    setAdding(false);
    setCustom("");
  };
  return (
    <section className="goals-editor" aria-label="Activities">
      {goals.map((g) => (
        <article key={g.id} className="activity-card goal-card">
          <div className="activity-title goal-title">
            <strong>{activityName(g, catalog)}</strong>
            <span className={`goal-priority p${g.priority ?? 2}`}>{PRIORITY[g.priority ?? 2]} priority</span>
          </div>
          <div className="time-grid goal-grid">
            <label>
              PER WEEK
              <select value={g.sessions_per_week} onChange={(e) => onUpdate(g.id, { sessions_per_week: Number(e.target.value) })}>
                {[1, 2, 3, 4, 5, 6, 7].map((n) => (
                  <option key={n} value={n}>
                    {n}×
                  </option>
                ))}
              </select>
            </label>
            <label>
              DURATION
              <select value={g.duration_minutes} onChange={(e) => onUpdate(g.id, { duration_minutes: Number(e.target.value) })}>
                {Array.from(new Set([15, 20, 30, 45, 60, 90, 120, 150, 180, 240, g.duration_minutes]))
                  .sort((a, b) => a - b)
                  .map((n) => (
                    <option key={n} value={n}>
                      {n < 120 ? `${n} min` : `${n / 60} h`}
                    </option>
                  ))}
              </select>
            </label>
            <label>
              RECOVERY
              <select value={g.min_gap_minutes} onChange={(e) => onUpdate(g.id, { min_gap_minutes: Number(e.target.value) })}>
                {Array.from(new Set([0, 360, 600, 720, 1440, 2880, g.min_gap_minutes]))
                  .sort((a, b) => a - b)
                  .map((n) => (
                    <option key={n} value={n}>
                      {n === 0 ? "None" : `${n / 60} h`}
                    </option>
                  ))}
              </select>
            </label>
            <label>
              PRIORITY
              <select value={g.priority ?? 2} onChange={(e) => onUpdate(g.id, { priority: Number(e.target.value) })}>
                <option value={3}>High</option>
                <option value={2}>Normal</option>
                <option value={1}>Low</option>
              </select>
            </label>
            {locations.length > 1 && (
              <label className="wide">
                WHERE
                <select
                  value={g.location_id ?? ""}
                  onChange={(e) => onUpdate(g.id, { location_id: e.target.value ? Number(e.target.value) : null })}
                >
                  <option value="">Current location</option>
                  {locations.map((l) => (
                    <option key={l.id} value={l.id}>
                      {l.name}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>
          <div className="activity-settings">
            <span className="activity-type">Outdoors</span>
            <div>
              One per day
              <input
                type="checkbox"
                className="goal-check"
                checked={g.separate_days}
                onChange={(e) => onUpdate(g.id, { separate_days: e.target.checked })}
                aria-label={`${activityName(g, catalog)} on separate days`}
              />
            </div>
          </div>
          {goals.length > 1 &&
            (confirm === g.id ? (
              <div className="delete-confirm" role="group">
                <span>Stop planning {activityName(g, catalog).toLowerCase()}?</span>
                <button className="danger" onClick={() => onArchive(g.id).then(() => setConfirm(null))}>
                  Remove
                </button>
                <button onClick={() => setConfirm(null)}>Keep</button>
              </div>
            ) : (
              <button className="text-button goal-remove" onClick={() => setConfirm(g.id)}>
                Remove activity
              </button>
            ))}
        </article>
      ))}
      {adding ? (
        <div className="goal-add-panel">
          <strong>Add an activity</strong>
          <div className="goal-chips">
            {catalog
              .filter((a) => !goals.some((g) => g.activity === a.key))
              .map((a) => (
                <button key={a.key} onClick={() => add(a.key)}>
                  {a.label}
                </button>
              ))}
          </div>
          <form
            className="goal-custom"
            onSubmit={(e) => {
              e.preventDefault();
              if (custom.trim()) add(custom.trim());
            }}
          >
            <input value={custom} onChange={(e) => setCustom(e.target.value)} placeholder="Or type your own (e.g. kayaking)" maxLength={64} />
            <button type="submit" disabled={!custom.trim()}>
              Add
            </button>
          </form>
          <button className="text-button" onClick={() => setAdding(false)}>
            Cancel
          </button>
        </div>
      ) : (
        <button className="add-activity" onClick={() => setAdding(true)}>
          <span>＋</span>Add an activity
        </button>
      )}
    </section>
  );
}

// ── Google Calendar import ─────────────────────────────────────────────────

export function CalendarImportPanel({
  status,
  onConnect,
  onSynced,
}: {
  status: CalendarStatus | null;
  onConnect: (importEvents: boolean) => void;
  onSynced: (result: SyncResult) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SyncResult | null>(null);
  if (!status?.configured) return null;
  const sync = async () => {
    setBusy(true);
    setError(null);
    try {
      const r = await api.calendarSync();
      setResult(r);
      onSynced(r);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="gcal-import">
      <div className="gcal-import-head">
        <div>
          <strong>Google Calendar</strong>
          <span>
            {!status.connected
              ? "Import your events as commitments."
              : status.can_import_events
                ? `Events become commitments${status.last_import_at ? ` · synced ${new Date(status.last_import_at).toLocaleString([], { hour: "numeric", minute: "2-digit", month: "short", day: "numeric" })}` : ""}`
                : "Connected for busy times only (no titles)."}
          </span>
        </div>
        {!status.connected ? (
          <button className="text-button" onClick={() => onConnect(true)}>
            Import calendar
          </button>
        ) : (
          <div className="gcal-actions">
            {!status.can_import_events && (
              <button className="text-button" onClick={() => onConnect(true)}>
                Show event titles
              </button>
            )}
            <button className="text-button" onClick={sync} disabled={busy}>
              {busy ? "Syncing…" : "Sync now"}
            </button>
          </div>
        )}
      </div>
      {status.connected && status.last_error && <p className="gcal-error">Last sync problem: {status.last_error}. Your previous commitments are kept.</p>}
      {error && <p className="gcal-error">{error}</p>}
      {result && (
        <p className="gcal-result">
          {result.mode === "events"
            ? `${result.added ?? 0} added · ${result.updated ?? 0} changed · ${result.removed ?? 0} removed`
            : `${result.busy_intervals ?? 0} busy blocks`}
          {result.conflicts.length > 0 &&
            ` · ${result.conflicts.length} planned ${result.conflicts.length === 1 ? "session now clashes" : "sessions now clash"}`}
          {result.replans.some((r) => r.decision === "proposed") && " · a new plan is ready to review on Today"}
        </p>
      )}
      <small>Read-only: Sunpocket never changes your Google events. Titles stay on this server and are never sent to the assistant.</small>
    </section>
  );
}

export function ImportedCommitmentCard({ c, onToggle }: { c: AvailabilityException; onToggle: (excluded: boolean) => void }) {
  const when = c.start_epoch
    ? `${dayOf(new Date(c.start_epoch * 1000).toISOString())} · ${c.all_day ? "All day" : `${clockOf(new Date(c.start_epoch * 1000).toISOString())}–${clockOf(new Date((c.end_epoch ?? c.start_epoch) * 1000).toISOString())}`}`
    : `${c.date} · ${c.start_local}–${c.end_local}`;
  const ignored = c.excluded || c.blocking === false;
  return (
    <article className={`activity-card imported-card ${ignored ? "ignored" : ""}`}>
      <div className="activity-title">
        <span className="gcal-badge" aria-hidden="true">
          G
        </span>
        <strong>{c.title || "Busy"}</strong>
        {c.recurring && <span className="imported-tag">repeats</span>}
      </div>
      <p className="imported-when">{when}</p>
      <div className="activity-settings">
        <span className="activity-type">
          {c.blocking === false ? `Not blocking (${c.status_detail ?? "free"})` : c.excluded ? "Ignored for scheduling" : "Blocks scheduling"}
        </span>
        {c.blocking !== false && (
          <label className="imported-toggle">
            Ignore
            <input type="checkbox" checked={!!c.excluded} onChange={(e) => onToggle(e.target.checked)} />
          </label>
        )}
      </div>
    </article>
  );
}

// ── Unified Today timeline ─────────────────────────────────────────────────

export function TodayTimeline({ refreshKey, onOpenPlan }: { refreshKey: unknown; onOpenPlan: (planId: number) => void }) {
  const [data, setData] = useState<Timeline | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let alive = true;
    api
      .timeline(7)
      .then((t) => alive && setData(t))
      .catch((e: Error) => alive && setError(e.message));
    return () => {
      alive = false;
    };
  }, [refreshKey]);
  if (error) return null;
  if (!data) return null;
  const now = Date.now() / 1000;
  const upcoming = data.items.filter((i) => i.end_epoch > now).slice(0, 40);
  if (!upcoming.length) return null;
  const byDay: Record<string, TimelineItem[]> = {};
  upcoming.forEach((i) => {
    const k = i.start.slice(0, 10);
    (byDay[k] ??= []).push(i);
  });
  return (
    <section className="today-timeline" aria-label="Your week">
      <h2>Coming up</h2>
      {Object.entries(byDay).map(([day, items]) => (
        <div key={day} className="tl-day">
          <div className="tl-day-label">{dayOf(day + "T12:00:00")}</div>
          {items.map((i) => (
            <button
              key={i.id}
              className={`tl-item ${i.type} ${i.suggested ? "suggested" : ""} ${i.excluded || i.blocking === false ? "ignored" : ""}`}
              onClick={() => i.plan_id && onOpenPlan(i.plan_id)}
              disabled={!i.plan_id}
            >
              <span className="tl-time">{i.all_day ? "All day" : `${clockOf(i.start)}–${clockOf(i.end)}`}</span>
              <span className="tl-title">
                {i.title}
                {i.type === "session" && i.suggested && <em> suggested</em>}
                {i.type === "session" && i.tentative && <em> tentative</em>}
                {i.type === "commitment" && i.source !== "manual" && <em> Google</em>}
              </span>
              {i.type === "session" && i.weather_ok_fraction != null && (
                <span className="tl-risk" title="Share of ensemble weather scenarios where this session's weather limits hold (not a calibrated probability)">
                  {Math.round(i.weather_ok_fraction * 100)}% OK
                </span>
              )}
            </button>
          ))}
        </div>
      ))}
    </section>
  );
}

// ── Privacy (You tab) ──────────────────────────────────────────────────────

export function PrivacySettings({
  goals,
  catalog,
  calendarConnected,
  onDisconnectCalendar,
  signedInWithPassword,
}: {
  goals: Goal[];
  catalog: ActivityInfo[];
  calendarConnected: boolean;
  onDisconnectCalendar: () => void;
  signedInWithPassword: boolean;
}) {
  const [msg, setMsg] = useState<string | null>(null);
  const [confirm, setConfirm] = useState<string | null>(null);
  const act = async (key: string, fn: () => Promise<unknown>, done: string) => {
    try {
      await fn();
      setMsg(done);
    } catch (e) {
      setMsg((e as Error).message);
    } finally {
      setConfirm(null);
    }
  };
  return (
    <section className="settings-section privacy-section" aria-label="Privacy">
      <h2>Privacy</h2>
      <ul className="privacy-facts">
        <li>Imported calendar titles stay on the Sunpocket server; the assistant only ever sees free/busy times.</li>
        <li>The assistant (Gemini) writes text only. Weather, rankings and schedules come from Sunpocket's own models.</li>
        <li>Learning uses only feedback you give; a skipped question or missing feedback never counts against a time.</li>
      </ul>
      {calendarConnected &&
        (confirm === "calendar" ? (
          <div className="delete-confirm" role="group">
            <span>Disconnect Google and delete every imported event?</span>
            <button className="danger" onClick={() => { setConfirm(null); onDisconnectCalendar(); setMsg("Google Calendar disconnected; imported events deleted."); }}>
              Delete
            </button>
            <button onClick={() => setConfirm(null)}>Keep</button>
          </div>
        ) : (
          <button className="text-button" onClick={() => setConfirm("calendar")}>
            Delete imported calendar data
          </button>
        ))}
      {goals.map((g) =>
        confirm === `learn-${g.activity}` ? (
          <div key={g.id} className="delete-confirm" role="group">
            <span>Forget what Sunpocket learned about your {activityName(g, catalog).toLowerCase()} preferences?</span>
            <button className="danger" onClick={() => act(g.activity, () => api.resetLearned(g.activity), "Learned preferences cleared.")}>
              Forget
            </button>
            <button onClick={() => setConfirm(null)}>Keep</button>
          </div>
        ) : (
          <button key={g.id} className="text-button" onClick={() => setConfirm(`learn-${g.activity}`)}>
            Forget learned {activityName(g, catalog).toLowerCase()} preferences
          </button>
        ),
      )}
      {signedInWithPassword && (
        <button className="text-button" onClick={() => act("logout", () => api.logoutAll(), "Signed out on every device. Sign in again to continue.")}>
          Sign out on all devices
        </button>
      )}
      {msg && <p className="privacy-msg">{msg}</p>}
    </section>
  );
}
