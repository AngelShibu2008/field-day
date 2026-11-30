// Manual scheduling and Google Calendar export.
//
// SchedulePicker: every day of the 7-day horizon from /api/plans/{id}/options, in a Recommended
// view (the optimizer's best in-limit windows) and an All dates view (every window, including
// low-scored ones and ones outside the user's own weather limits). Your limits are preferences:
// a time outside them can be chosen after a warning. Safety limits and clashes with other
// sessions are mandatory: those times are shown but can't be chosen.
//
// GoogleExportPanel: preview → choose sessions → confirm. Nothing is written before confirming.

import { useEffect, useMemo, useState } from "react";
import { api, type CalendarStatus, type ExportPreview, type OptionDay, type OptionSlot, type Plan } from "./api";

type Unit = "C" | "F";

const DAY_MS = 86_400_000;

/** Wall-clock "3:30 PM" from an ISO string carrying the location's offset (no browser-tz shift). */
function wall(iso: string) {
  const h = Number(iso.slice(11, 13));
  const m = iso.slice(14, 16);
  return `${h % 12 || 12}:${m} ${h < 12 ? "AM" : "PM"}`;
}

function dayName(date: string, today: string) {
  if (date === today) return "Today";
  const t = Date.parse(`${today}T00:00:00Z`);
  if (Date.parse(`${date}T00:00:00Z`) - t === DAY_MS) return "Tomorrow";
  return fullDay(date);
}

/** "Tue, Dec 1" for the local date of an ISO string (no browser-tz shift). */
function fullDay(iso: string) {
  // Same locale as the rest of the app (App.tsx formatDate).
  return new Date(`${iso.slice(0, 10)}T12:00:00Z`).toLocaleDateString("en-US", { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
}

function deg(c: number, unit: Unit) {
  return `${Math.round(unit === "C" ? c : (c * 9) / 5 + 32)}°`;
}

function pct(x: number | null) {
  return x === null ? "–" : `${Math.round(x * 100)}`;
}

const STATUS_LABEL: Record<OptionSlot["status"], string> = {
  recommended: "Recommended",
  ok: "Within your limits",
  warning: "Outside your limits",
  blocked: "Not available",
  taken: "In your plan",
  current: "Current time",
};

function weatherLine(s: OptionSlot, unit: Unit) {
  if (s.provisional) return "Forecast not out yet";
  const w = s.weather;
  return `${w.condition_text ?? ""} · ${deg(w.feelslike_c, unit)} feels · ${Math.round(w.chance_of_rain)}% rain · ${Math.round(w.wind_kph)} kph`;
}

export function SchedulePicker({
  planId,
  sessionId,
  title,
  today,
  unit,
  startDay,
  onPick,
  onCancel,
}: {
  planId: number;
  sessionId?: number;
  title: string;
  today: string;
  unit: Unit;
  startDay?: string; // e.g. today, for "I want to exercise today"
  onPick: (candidateId: number, override: boolean) => Promise<boolean>;
  onCancel: () => void;
}) {
  const [days, setDays] = useState<OptionDay[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [view, setView] = useState<"recommended" | "all">(startDay ? "all" : "recommended");
  const [openDay, setOpenDay] = useState<string | null>(startDay ?? null);
  const [fine, setFine] = useState(false);
  const [selected, setSelected] = useState<OptionSlot | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setDays(null);
    api
      .planOptions(planId, sessionId)
      .then((o) => !cancelled && setDays(o.days))
      .catch((e) => !cancelled && setError(e instanceof Error ? e.message : "Couldn’t load times"));
    return () => {
      cancelled = true;
    };
  }, [planId, sessionId]);

  const byId = useMemo(() => new Map((days ?? []).flatMap((d) => d.slots.map((s) => [s.id, s] as const))), [days]);
  const todayEntry = days?.find((d) => d.date === today) ?? null;
  const bestToday = todayEntry?.best_candidate_id ? byId.get(todayEntry.best_candidate_id) ?? null : null;

  const choose = async () => {
    if (!selected) return;
    setSaving(true);
    const ok = await onPick(selected.id, selected.needs_override);
    setSaving(false);
    if (ok) setSelected(null);
  };

  const chip = (s: OptionSlot) => (
    <button
      type="button"
      key={s.id}
      className={`slot ${s.status} ${selected?.id === s.id ? "on" : ""}`}
      disabled={!s.selectable}
      aria-pressed={selected?.id === s.id}
      title={s.selectable ? weatherLine(s, unit) : s.blocked_reasons.join("; ") || STATUS_LABEL[s.status]}
      onClick={() => setSelected(s)}
    >
      <strong>{wall(s.start)}</strong>
      <small>
        {s.status === "warning" ? "⚠ " : ""}
        {s.provisional ? "no forecast" : `${pct(s.suitability)}% · ${Math.round(s.weather.chance_of_rain)}%☂`}
      </small>
    </button>
  );

  return (
    <div className="schedule-picker" role="group" aria-label={title}>
      <div className="time-picker-head">
        <strong>{title}</strong>
        <button type="button" onClick={onCancel}>
          Cancel
        </button>
      </div>

      <div className="sp-views" role="tablist">
        {(["recommended", "all"] as const).map((v) => (
          <button key={v} role="tab" aria-selected={view === v} className={view === v ? "on" : ""} onClick={() => setView(v)}>
            {v === "recommended" ? "Recommended" : "All dates"}
          </button>
        ))}
      </div>

      {error && <small className="warning">{error}</small>}
      {!days && !error && <small>Loading the next 7 days…</small>}

      {days && (
        <div className="sp-today">
          <span>Want to go today?</span>
          {bestToday ? (
            <button type="button" onClick={() => setSelected(bestToday)}>
              Best time today: <strong>{wall(bestToday.start)}</strong>
              {bestToday.status === "warning" ? " · outside your limits" : ` · ${pct(bestToday.suitability)}% match`}
            </button>
          ) : (
            <small>{todayEntry?.note ?? "No time left today."}</small>
          )}
        </div>
      )}

      {days && view === "recommended" && (
        <div className="sp-days">
          {days.map((d) => {
            const recs = d.recommended_ids.map((id) => byId.get(id)).filter((s): s is OptionSlot => !!s);
            return (
              <div className="sp-day" key={d.date}>
                <div className="sp-day-head">
                  <span>{dayName(d.date, today)}</span>
                  {recs.length === 0 && (
                    <button type="button" className="text-button" onClick={() => { setView("all"); setOpenDay(d.date); }}>
                      {d.slots.some((s) => s.selectable) ? "No recommended time · see all" : d.note ?? "No open time"}
                    </button>
                  )}
                </div>
                {recs.length > 0 && <div className="sp-slots">{recs.map(chip)}</div>}
              </div>
            );
          })}
        </div>
      )}

      {days && view === "all" && (
        <div className="sp-days">
          <label className="sp-fine">
            <input type="checkbox" checked={fine} onChange={(e) => setFine(e.target.checked)} /> Every 15 minutes
          </label>
          {days.map((d) => {
            const best = d.best_candidate_id ? byId.get(d.best_candidate_id) : undefined;
            const shown = fine ? d.slots : d.slots.filter((s) => s.start.slice(14, 16) === "00" || s.id === d.best_candidate_id || s.status === "current");
            const counts = {
              good: d.slots.filter((s) => s.status === "recommended" || s.status === "ok").length,
              warn: d.slots.filter((s) => s.status === "warning").length,
              blocked: d.slots.filter((s) => s.status === "blocked").length,
            };
            return (
              <details
                className="sp-day"
                key={d.date}
                open={openDay === d.date}
                onToggle={(e) => (e.currentTarget as HTMLDetailsElement).open && setOpenDay(d.date)}
              >
                <summary className="sp-day-head">
                  <span>{dayName(d.date, today)}</span>
                  <small>
                    {d.slots.length === 0
                      ? d.note
                      : `${counts.good} within limits · ${counts.warn} outside${counts.blocked ? ` · ${counts.blocked} unavailable` : ""}${best ? ` · best ${wall(best.start)}` : ""}`}
                  </small>
                </summary>
                {shown.length > 0 && <div className="sp-slots">{shown.map(chip)}</div>}
                {d.slots.length > 0 && !d.slots.some((s) => s.selectable) && <small className="warning">{d.note}</small>}
              </details>
            );
          })}
          <p className="sp-legend">
            <span className="slot recommended" /> recommended <span className="slot ok" /> within your limits{" "}
            <span className="slot warning" /> outside your limits (you can still choose) <span className="slot blocked" /> unsafe or
            clashes
          </p>
        </div>
      )}

      {selected && (
        <div className={`sp-detail ${selected.status}`} role="region" aria-label="Selected time">
          <strong>
            {dayName(selected.start.slice(0, 10), today)} {wall(selected.start)}–{wall(selected.end)}
            {selected.activity_label ? ` · ${selected.activity_label}` : ""}
          </strong>
          <span>{weatherLine(selected, unit)}</span>
          <span>
            {STATUS_LABEL[selected.status]} · match {pct(selected.suitability)}%
            {selected.rank ? ` · ranked #${selected.rank}` : ""}
          </span>
          {selected.risk_warning && <span className="warning">{selected.risk_warning}</span>}
          {selected.needs_override && (
            <p className="warning">
              This time is outside your limits: {selected.warnings.join("; ")}. Your limits are preferences, so you can
              still choose it. Safety limits and your other sessions are always respected.
            </p>
          )}
          <div>
            <button type="button" onClick={() => setSelected(null)} disabled={saving}>
              Back
            </button>
            <button type="button" className={selected.needs_override ? "danger" : "primary"} onClick={choose} disabled={saving}>
              {saving ? "Saving…" : selected.needs_override ? "Choose anyway" : "Choose this time"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export function GoogleExportPanel({
  plan,
  status,
  onConnect,
  onIcs,
  onExported,
}: {
  plan: Plan;
  status: CalendarStatus | null;
  onConnect: (write: boolean) => void;
  onIcs: () => void;
  onExported?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState<ExportPreview | null>(null);
  const [chosen, setChosen] = useState<Set<number>>(new Set());
  const [removeStale, setRemoveStale] = useState<Set<string>>(new Set());
  const [working, setWorking] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    setError(null);
    setMessage(null);
    try {
      const p = await api.calendarExportPreview(plan.id);
      setPreview(p);
      setChosen(new Set(p.events.filter((e) => e.action !== "unchanged").map((e) => e.session_id)));
      setRemoveStale(new Set());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn’t prepare the export");
    }
  };
  useEffect(() => {
    if (open) load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, plan.id, plan.sessions.map((s) => `${s.id}:${s.candidate_id}`).join(",")]);

  const toggle = <T,>(set: Set<T>, value: T, setter: (s: Set<T>) => void) => {
    const next = new Set(set);
    if (next.has(value)) next.delete(value);
    else next.add(value);
    setter(next);
  };

  const confirm = async () => {
    if (!preview) return;
    setWorking(true);
    setError(null);
    try {
      const r = await api.calendarExport(plan.id, [...chosen], [...removeStale]);
      const a = r.applied!;
      setMessage(
        `Done: ${a.created} added, ${a.updated} updated${a.removed ? `, ${a.removed} old event(s) removed` : ""}.`,
      );
      onExported?.();
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Export failed");
    } finally {
      setWorking(false);
    }
  };

  if (!open) {
    const upcoming = plan.sessions.length;
    const ready = plan.status === "accepted";
    return (
      <div className={`gcal-export gcal-cta${ready ? "" : " pending"}`}>
        <button type="button" className="gcal-open" onClick={() => setOpen(true)}>
          <span className="gcal-cta-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <rect x="3.5" y="5" width="17" height="15" rx="2.5" />
              <path d="M3.5 10h17M8 3v4M16 3v4M12 13v4M10 15h4" />
            </svg>
          </span>
          <span className="gcal-cta-text">
            <strong>Add to Google Calendar</strong>
            <small>
              {ready
                ? `${upcoming} session${upcoming === 1 ? "" : "s"} · you’ll see a preview before anything is added`
                : "Accept the plan first, then add it to your calendar"}
            </small>
          </span>
          <span className="gcal-cta-arrow" aria-hidden="true">→</span>
        </button>
        <button type="button" className="text-button" onClick={onIcs}>
          Or download an .ics file
        </button>
      </div>
    );
  }

  const accepted = plan.status === "accepted";
  const label = { create: "New", update: "Update", unchanged: "Already added" } as const;
  const changes = preview ? preview.events.filter((e) => chosen.has(e.session_id) && e.action !== "unchanged").length : 0;
  return (
    <div className="gcal-export open" role="region" aria-label="Export to Google Calendar">
      <div className="time-picker-head">
        <strong>Export to Google Calendar</strong>
        <button type="button" onClick={() => setOpen(false)}>
          Close
        </button>
      </div>
      {error && <small className="warning">{error}</small>}
      {message && <small className="gcal-note">{message}</small>}
      {!preview && !error && <small>Preparing a preview…</small>}
      {preview && (
        <>
          {!preview.configured || status?.configured === false ? (
            <small>Google Calendar isn’t set up on this server. Use the .ics file instead.</small>
          ) : !preview.connected ? (
            <button type="button" className="primary" onClick={() => onConnect(true)}>
              Connect Google Calendar (with permission to add events)
            </button>
          ) : !preview.can_write ? (
            <button type="button" className="primary" onClick={() => onConnect(true)}>
              Allow Sunpocket to add events to Google Calendar
            </button>
          ) : null}
          {!accepted && <small className="warning">Accept the plan first. These are the events it would add:</small>}
          <ul className="gcal-preview">
            {preview.events.length === 0 && <li>No upcoming sessions to export.</li>}
            {preview.events.map((e) => (
              <li key={e.session_id} className={e.action}>
                <label>
                  <input
                    type="checkbox"
                    checked={chosen.has(e.session_id)}
                    disabled={e.action === "unchanged"}
                    onChange={() => toggle(chosen, e.session_id, setChosen)}
                  />
                  <span>
                    <strong>{e.summary}</strong>
                    <small>
                      {fullDay(e.start_local)} · {wall(e.start_local)}–{wall(e.end_local)}
                    </small>
                  </span>
                  <em>{label[e.action]}</em>
                </label>
              </li>
            ))}
          </ul>
          {preview.stale.length > 0 && (
            <div className="gcal-stale">
              <small>These Sunpocket events are no longer in your plan. Remove them from Google Calendar?</small>
              {preview.stale.map((x) => (
                <label key={x.event_id}>
                  <input type="checkbox" checked={removeStale.has(x.event_id)} onChange={() => toggle(removeStale, x.event_id, setRemoveStale)} />
                  {fullDay(x.start_local)} {wall(x.start_local)}–{wall(x.end_local)} <small>({x.reason})</small>
                </label>
              ))}
            </div>
          )}
          <small className="gcal-note">
            Events go to your primary calendar as “busy”. Sunpocket only changes events it created, and never imports them back
            as commitments.
          </small>
          <div className="gcal-actions">
            <button type="button" className="text-button" onClick={onIcs}>
              Download .ics instead
            </button>
            <button
              type="button"
              className="primary"
              disabled={working || !accepted || !preview.can_write || (changes === 0 && removeStale.size === 0)}
              onClick={confirm}
            >
              {working
                ? "Exporting…"
                : changes || removeStale.size
                  ? `Confirm: ${changes} event${changes === 1 ? "" : "s"}${removeStale.size ? `, remove ${removeStale.size}` : ""}`
                  : "Nothing new to export"}
            </button>
          </div>
        </>
      )}
    </div>
  );
}
