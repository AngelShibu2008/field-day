// The five analytical interfaces: radar dashboard, intelligent calendar (alternatives),
// preference dashboard, schedule-risk dashboard, recommendation explanations.
// Everything shown comes from backend model outputs; nothing is computed or invented here.

import { useEffect, useMemo, useRef, useState } from "react";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import {
  api,
  type Alerts,
  type Alternatives,
  type Calibration,
  type Comparison,
  type ComparisonWindow,
  type Learned,
  type NowcastMethod,
  type Plan,
  type PlanExplain,
  type PlanRisk,
  type PointNowcast,
  type RadarFrameMeta,
  type RadarMotion,
  type RadarSessions,
  type RadarTimeline,
  type ReplanResult,
  type SolverRow,
  type Timeline,
  type WhatIf,
} from "./api";

const pct = (x: number | null | undefined, digits = 0) => (x == null ? "—" : `${(x * 100).toFixed(digits)}%`);
const num = (x: number | null | undefined, digits = 2) => (x == null ? "—" : x.toFixed(digits));
const clockOf = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const dayOf = (iso: string) => new Date(iso).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });

/** Changes whenever the plan or any of its sessions changes (moves, locks, adds, removes, status). */
function planKey(plan: Plan | null) {
  return plan ? `${plan.id}:${plan.status}:${plan.sessions.map((x) => `${x.id}@${x.candidate_id}${x.locked ? "L" : ""}`).join(",")}` : "";
}

function useLoad<T>(fn: () => Promise<T>, deps: unknown[]): { data: T | null; error: string | null; loading: boolean; reload: () => void } {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    fn()
      .then((d) => alive && setData(d))
      .catch((e: Error) => alive && setError(e.message))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, tick]);
  return { data, error, loading, reload: () => setTick((t) => t + 1) };
}

function Panel({ title, subtitle, children, action }: { title: string; subtitle?: string; children: React.ReactNode; action?: React.ReactNode }) {
  return (
    <section className="ins-panel">
      <div className="ins-panel-head">
        <div>
          <h2>{title}</h2>
          {subtitle && <p>{subtitle}</p>}
        </div>
        {action}
      </div>
      {children}
    </section>
  );
}

function Note({ children, tone = "muted" }: { children: React.ReactNode; tone?: "muted" | "warn" | "error" }) {
  return <p className={`ins-note ${tone}`}>{children}</p>;
}

function Stat({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="ins-stat">
      <span>{label}</span>
      <strong>{value}</strong>
      {hint && <small>{hint}</small>}
    </div>
  );
}

// ── 1. Radar dashboard ─────────────────────────────────────────────────────

export function RadarDashboard({ locationId, locationName }: { locationId: number | null; locationName: string }) {
  const [method, setMethod] = useState<"optical_flow" | "persistence" | "steps">("optical_flow");
  const timeline = useLoad<RadarTimeline | null>(() => (locationId ? api.radarTimeline(locationId, method) : Promise.resolve(null)), [locationId, method]);
  const motion = useLoad<RadarMotion | null>(() => (locationId ? api.radarMotion(locationId) : Promise.resolve(null)), [locationId]);
  const nowcast = useLoad<PointNowcast | null>(() => (locationId ? api.nowcast(locationId) : Promise.resolve(null)), [locationId]);
  const ensemble = useLoad<PointNowcast | null>(() => (locationId ? api.nowcastEnsemble(locationId) : Promise.resolve(null)), [locationId]);
  const alerts = useLoad<Alerts | null>(() => (locationId ? api.alerts(locationId) : Promise.resolve(null)), [locationId]);
  const mySessions = useLoad<RadarSessions | null>(() => (locationId ? api.radarSessions(locationId) : Promise.resolve(null)), [locationId]);

  // STEPS is computed in the background: poll until the ensemble is ready
  const computing = !!(timeline.data && timeline.data.available && timeline.data.predicted_note?.includes("being computed"));
  useEffect(() => {
    if (!computing) return;
    const id = window.setTimeout(() => timeline.reload(), 8000);
    return () => window.clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [computing, timeline.data]);
  const frames: RadarFrameMeta[] = useMemo(() => {
    const t = timeline.data;
    return t && t.available ? [...t.observed, ...t.predicted] : [];
  }, [timeline.data]);
  const lastObserved = timeline.data && timeline.data.available ? timeline.data.observed.length - 1 : 0;
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [opacity, setOpacity] = useState(0.75);
  const [showVectors, setShowVectors] = useState(true);
  const [urls, setUrls] = useState<Record<string, string>>({});

  useEffect(() => {
    setIndex(lastObserved);
  }, [lastObserved, frames.length]);
  useEffect(() => {
    if (!playing || !frames.length) return;
    const id = window.setInterval(() => setIndex((i) => (i + 1) % frames.length), 700);
    return () => window.clearInterval(id);
  }, [playing, frames.length]);
  // overlays need the auth header, so they are fetched as blobs
  // Object URLs stay valid while the screen is open (the map may still show one during a method
  // switch); they are all released when the dashboard unmounts.
  const created = useRef<Record<string, string>>({});
  useEffect(() => {
    let alive = true;
    frames.forEach((f) => {
      if (created.current[f.image_url]) return;
      api
        .radarImage(f.image_url)
        .then((u) => {
          created.current[f.image_url] = u;
          if (alive) setUrls((m) => ({ ...m, [f.image_url]: u }));
          else URL.revokeObjectURL(u);
        })
        .catch(() => undefined);
    });
    return () => {
      alive = false;
    };
  }, [frames]);
  useEffect(
    () => () => {
      Object.values(created.current).forEach((u) => URL.revokeObjectURL(u));
      created.current = {};
    },
    [],
  );

  const mapEl = useRef<HTMLDivElement | null>(null);
  const map = useRef<L.Map | null>(null);
  const overlay = useRef<L.ImageOverlay | null>(null);
  const vectorLayer = useRef<L.LayerGroup | null>(null);
  const t = timeline.data && timeline.data.available ? timeline.data : null;

  useEffect(() => {
    if (!mapEl.current || !t || map.current) return;
    const m = L.map(mapEl.current, { zoomControl: true, attributionControl: true }).setView([t.center.lat, t.center.lon], 9);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 12,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    }).addTo(m);
    m.attributionControl.addAttribution(t.attribution);
    L.circleMarker([t.center.lat, t.center.lon], { radius: 7, color: "#913e61", weight: 3, fillColor: "#fff", fillOpacity: 1 })
      .bindTooltip(locationName)
      .addTo(m);
    vectorLayer.current = L.layerGroup().addTo(m);
    map.current = m;
    return () => {
      m.remove();
      map.current = null;
      overlay.current = null;
    };
  }, [t, locationName]);

  const frame = frames[index];
  useEffect(() => {
    const m = map.current;
    if (!m || !frame) return;
    const url = urls[frame.image_url];
    if (!url) return;
    if (!overlay.current) overlay.current = L.imageOverlay(url, frame.bounds, { opacity, interactive: false }).addTo(m);
    else {
      overlay.current.setUrl(url);
      overlay.current.setBounds(L.latLngBounds(frame.bounds));
    }
  }, [frame, urls]);
  useEffect(() => {
    overlay.current?.setOpacity(opacity);
  }, [opacity]);

  useEffect(() => {
    const layer = vectorLayer.current;
    if (!layer) return;
    layer.clearLayers();
    const mo = motion.data;
    if (!showVectors || !mo || !mo.available) return;
    const minutes = 15; // arrow = distance moved in 15 min
    mo.vectors.forEach((v) => {
      const dLat = (v.v_ms * minutes * 60) / 111_320;
      const dLon = (v.u_ms * minutes * 60) / (111_320 * Math.cos((v.lat * Math.PI) / 180));
      const end: [number, number] = [v.lat + dLat, v.lon + dLon];
      L.polyline([[v.lat, v.lon], end], { color: "#422a35", weight: 1.5, opacity: 0.7 }).addTo(layer);
      L.circleMarker(end, { radius: 1.5, color: "#422a35", weight: 1, fillOpacity: 1 }).addTo(layer);
    });
  }, [motion.data, showVectors, t]);

  if (!locationId) return <Note>Add a location first.</Note>;
  return (
    <div className="ins-grid">
      <Panel
        title="Radar"
        subtitle={t ? `${t.observed.length} observed frames · ${t.predicted.length} predicted` : undefined}
        action={
          <div className="ins-seg">
            {(["optical_flow", "persistence", "steps"] as const).map((m) => (
              <button key={m} className={method === m ? "on" : ""} onClick={() => setMethod(m)}>
                {m === "optical_flow" ? "Optical flow" : m === "persistence" ? "Persistence" : "Ensemble (STEPS)"}
              </button>
            ))}
          </div>
        }
      >
        {timeline.loading && !t && <Note>Loading radar… the first load downloads and decodes NOAA MRMS files (about 10 s).</Note>}
        {timeline.error && <Note tone="error">{timeline.error}</Note>}
        {timeline.data && !timeline.data.available && <Note tone="warn">Radar unavailable: {timeline.data.reason}</Note>}
        {t && (
          <>
            <div className="ins-map-wrap">
              <div ref={mapEl} className="ins-map" />
              {frame && (
                <div className={`ins-frame-badge ${frame.observed ? "observed" : "predicted"} ${frame.category ?? ""}`}>
                  {frame.observed ? "Observed" : `${frame.category === "probabilistic" ? "Ensemble mean" : "Predicted"} +${frame.lead_min} min`} · {clockOf(frame.valid_time)}
                  {frame.coverage < 0.99 && ` · ${pct(1 - frame.coverage)} no coverage`}
                </div>
              )}
            </div>
            <div className="ins-timeline">
              <button className="ins-play" onClick={() => setPlaying((p) => !p)} aria-label={playing ? "Pause" : "Play"}>
                {playing ? "❚❚" : "▶"}
              </button>
              <input
                type="range"
                min={0}
                max={Math.max(frames.length - 1, 0)}
                value={index}
                onChange={(e) => {
                  setPlaying(false);
                  setIndex(Number(e.target.value));
                }}
                aria-label="Frame"
              />
              <span className="ins-split" style={{ left: `${((lastObserved + 0.5) / Math.max(frames.length, 1)) * 100}%` }}>
                now
              </span>
            </div>
            <div className="ins-controls">
              <label>
                Opacity
                <input type="range" min={0.2} max={1} step={0.05} value={opacity} onChange={(e) => setOpacity(Number(e.target.value))} />
              </label>
              <label className="ins-check">
                <input type="checkbox" checked={showVectors} onChange={(e) => setShowVectors(e.target.checked)} /> Motion vectors (15 min)
              </label>
            </div>
            <div className="ins-legend">
              {t.legend.map((l, i) => (
                <span key={i}>
                  <i style={{ background: l.color }} />
                  {l.no_coverage ? "no coverage" : `≥${l.min_mmh}`}
                </span>
              ))}
              <span className="unit">mm/h</span>
            </div>
            {t.predicted_note && <Note tone="warn">Predicted frames unavailable: {t.predicted_note}</Note>}
            {motion.data && motion.data.available && (
              <Note>
                Rain moving {motion.data.mean_direction_deg == null ? "very little" : `toward ${compass(motion.data.mean_direction_deg)} at ${num(motion.data.mean_speed_ms, 1)} m/s`}. {motion.data.note}
              </Note>
            )}
          </>
        )}
      </Panel>

      <Panel title="Rain at your spot" subtitle="Point nowcast from radar, next 1–2 hours">
        {nowcast.data && nowcast.data.available ? (
          <NowcastChart data={nowcast.data} />
        ) : (
          <Note tone="warn">{nowcast.data && !nowcast.data.available ? nowcast.data.reason : nowcast.error ?? "Loading…"}</Note>
        )}
        <div className="ins-subhead">Probabilistic ensemble (pySTEPS)</div>
        {ensemble.data && ensemble.data.available ? (
          <NowcastChart data={ensemble.data} />
        ) : (
          <Note>{ensemble.data && !ensemble.data.available ? ensemble.data.reason : "Loading…"}</Note>
        )}
      </Panel>

      <Panel title="Your sessions in the next hours" subtitle="Radar rain risk against each activity's own rain limit">
        {mySessions.data?.available === false && <Note tone="warn">{mySessions.data.reason}</Note>}
        {mySessions.data?.note && <Note>{mySessions.data.note}</Note>}
        {mySessions.data?.sessions?.map((x) => (
          <div key={x.session_id} className="ins-runrisk">
            <span>
              {x.activity_label} · {clockOf(x.start)}
              {x.suggested && <em> suggested</em>}
            </span>
            <div className="ins-meter">
              <i style={{ width: pct(x.radar_p_rain ?? 0), background: x.over_limit ? "#c0392b" : undefined }} />
            </div>
            <strong>{x.radar_missing ? "no data" : pct(x.radar_p_rain)}</strong>
            <small>
              {x.over_limit ? `Above your ${x.rain_limit_pct}% rain limit for this activity` : `Limit ${x.rain_limit_pct}%`}
              {x.radar_max_mmh != null && ` · up to ${num(x.radar_max_mmh, 1)} mm/h nearby`}
            </small>
          </div>
        ))}
        <Note>Share of radar cells within 3 km forecast to rain (heuristic, not a calibrated probability).</Note>
      </Panel>

      <Panel title="Weather alerts" subtitle="National Weather Service">
        {alerts.data?.available === false && <Note>{alerts.data.reason}</Note>}
        {alerts.data?.alerts?.length === 0 && <Note>No active alerts.</Note>}
        {alerts.data?.alerts?.map((a, i) => (
          <div key={i} className={`ins-alert sev-${(a.severity || "").toLowerCase()}`}>
            <strong>{a.event}</strong>
            <span>{a.severity}</span>
            {a.headline && <p>{a.headline}</p>}
          </div>
        ))}
        {alerts.data?.note && <Note>{alerts.data.note}</Note>}
      </Panel>
    </div>
  );
}

function compass(deg: number) {
  return ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"][Math.round(deg / 45) % 8];
}

function NowcastChart({ data }: { data: Extract<PointNowcast, { available: true }> }) {
  const methods = Object.values(data.methods).filter((m): m is NowcastMethod => !!m.series);
  const all = methods.flatMap((m) => m.series.flatMap((s) => [s.mean_mmh ?? 0, ...(s.quantiles_mmh ?? [])]));
  const maxY = Math.max(data.threshold_mmh * 2, ...all, 0.5);
  const maxX = Math.max(...methods.map((m) => m.horizon_min), 60);
  const W = 320,
    H = 140,
    P = 28;
  const x = (m: number) => P + (m / maxX) * (W - P - 8);
  const y = (v: number) => H - P + -((v / maxY) * (H - P - 8));
  const colors: Record<string, string> = { optical_flow: "#913e61", persistence: "#a08890", steps: "#3a7bd5" };
  return (
    <div className="ins-chart">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label="Rain rate forecast">
        <line x1={P} x2={W - 8} y1={y(0)} y2={y(0)} stroke="var(--line)" />
        <line x1={P} x2={W - 8} y1={y(data.threshold_mmh)} y2={y(data.threshold_mmh)} stroke="#e0a030" strokeDasharray="4 3" />
        <text x={W - 10} y={y(data.threshold_mmh) - 3} textAnchor="end" className="ins-axis">
          rain threshold {data.threshold_mmh} mm/h
        </text>
        {[0, maxY / 2, maxY].map((v) => (
          <text key={v} x={P - 4} y={y(v) + 3} textAnchor="end" className="ins-axis">
            {v.toFixed(1)}
          </text>
        ))}
        {[0, maxX / 2, maxX].map((m) => (
          <text key={m} x={x(m)} y={H - 10} textAnchor="middle" className="ins-axis">
            +{Math.round(m)}m
          </text>
        ))}
        {methods.map((m) => {
          const pts = m.series.filter((s) => s.mean_mmh != null);
          const band = m.series.filter((s) => s.quantiles_mmh);
          return (
            <g key={m.method}>
              {m.method !== "persistence" && band.length > 1 && (
                <path
                  d={`M${band.map((s) => `${x(s.lead_min)},${y(s.quantiles_mmh![2])}`).join("L")}L${[...band].reverse().map((s) => `${x(s.lead_min)},${y(s.quantiles_mmh![0])}`).join("L")}Z`}
                  fill={colors[m.method] ?? "#888"}
                  opacity={0.12}
                />
              )}
              <polyline fill="none" stroke={colors[m.method] ?? "#888"} strokeWidth={2} points={pts.map((s) => `${x(s.lead_min)},${y(s.mean_mmh!)}`).join(" ")} />
            </g>
          );
        })}
      </svg>
      <div className="ins-chart-legend">
        {methods.map((m) => (
          <span key={m.method}>
            <i style={{ background: colors[m.method] ?? "#888" }} />
            {m.method === "optical_flow" ? "Optical flow" : m.method === "steps" ? `STEPS mean (${m.members} members)` : "Persistence"}
            {" · "}
            {m.arrival_min == null ? "no rain arrival in horizon" : `rain from +${m.arrival_min} min`}
          </span>
        ))}
      </div>
      <Note>
        Now: {data.observed_point_mmh == null ? "no radar coverage here" : `${num(data.observed_point_mmh)} mm/h`} · radar {num(data.data_age_minutes, 0)} min old. Shaded band: 10–90 %{" "}
        {methods.some((m) => m.members > 1) ? "across ensemble members" : "of nearby cells (spatial spread, not a calibrated probability)"}.
      </Note>
    </div>
  );
}

// ── 2. Intelligent calendar: week view + alternative schedules ─────────────

export function CalendarDashboard({ plan, onAdopt }: { plan: Plan | null; onAdopt: (p: Plan) => void }) {
  const alts = useLoad<Alternatives | null>(() => (plan ? api.planAlternatives(plan.id) : Promise.resolve(null)), [planKey(plan)]);
  const [preview, setPreview] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (!plan) return <Note>Make a plan first (Plan → Find my best schedule).</Note>;
  const shown = alts.data?.alternatives.find((a) => a.profile === preview);
  return (
    <div className="ins-grid">
      <Panel title="This week" subtitle={`${plan.sessions.length} of ${(plan.goals ?? [plan.goal]).reduce((n, g) => n + g.sessions_per_week, 0)} sessions · grey = commitments · solid = accepted · dashed = ${shown ? shown.label.toLowerCase() : "suggested"}`}>
        <WeekGrid plan={plan} highlight={shown?.sessions.map((s) => ({ start: s.start, end: s.end })) ?? null} />
      </Panel>
      <Panel title="Other ways to schedule it" subtitle="Same windows, different priorities. Hard limits are identical in every option.">
        {alts.loading && <Note>Solving five variants…</Note>}
        {alts.error && <Note tone="error">{alts.error}</Note>}
        {alts.data?.note && <Note tone="warn">{alts.data.note}</Note>}
        {error && <Note tone="error">{error}</Note>}
        <div className="ins-alt-list">
          {alts.data?.alternatives.map((a) => (
            <div key={a.profile} className={`ins-alt ${preview === a.profile ? "on" : ""} ${a.profile === (plan.profile ?? "balanced") ? "current" : ""}`}>
              <button className="ins-alt-main" onClick={() => setPreview(preview === a.profile ? null : a.profile)}>
                <strong>
                  {a.label}
                  {a.profile === (plan.profile ?? "balanced") && <em> current</em>}
                </strong>
                <span>{a.description}</span>
                <div className="ins-alt-metrics">
                  <span>{a.scheduled} sessions</span>
                  <span>{a.changes} changed</span>
                  {a.risk.available && <span>{pct(a.risk.p_goal_met)} all OK*</span>}
                  {a.risk.available && <span>{num(a.risk.expected_sessions_ok, 1)} expected OK*</span>}
                </div>
              </button>
              {a.profile !== (plan.profile ?? "balanced") && plan.status !== "superseded" && (
                <button
                  className="text-button"
                  disabled={busy !== null}
                  onClick={async () => {
                    setBusy(a.profile);
                    setError(null);
                    try {
                      onAdopt(await api.adoptAlternative(plan.id, a.profile));
                    } catch (e) {
                      setError((e as Error).message);
                    } finally {
                      setBusy(null);
                    }
                  }}
                >
                  {busy === a.profile ? "Building…" : "Review this"}
                </button>
              )}
            </div>
          ))}
        </div>
        {alts.data?.risk_available && <Note>* Share of ensemble weather scenarios (Open-Meteo) — a frequency, not a calibrated probability.</Note>}
      </Panel>
    </div>
  );
}

function WeekGrid({ plan, highlight }: { plan: Plan; highlight: { start: string; end: string }[] | null }) {
  // One canonical source: the unified timeline (manual + imported commitments, accepted and suggested sessions).
  const tl = useLoad<Timeline>(() => api.timeline(7), [planKey(plan)]);
  const days = useMemo(() => {
    const out: string[] = [];
    const start = new Date();
    for (let i = 0; i < 7; i++) {
      const d = new Date(start);
      d.setDate(d.getDate() + i);
      out.push(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`);
    }
    return out;
  }, []);
  const H0 = 5,
    H1 = 22;
  const top = (iso: string) => {
    const d = new Date(iso);
    return Math.max(0, Math.min(100, ((d.getHours() + d.getMinutes() / 60 - H0) / (H1 - H0)) * 100));
  };
  const height = (a: string, b: string) => {
    const span = (Date.parse(b) - Date.parse(a)) / 3600000;
    return Math.max(Math.min((span / (H1 - H0)) * 100, 100 - top(a)), 3);
  };
  const localDate = (iso: string) => iso.slice(0, 10);
  const items = tl.data?.items ?? [];
  return (
    <div className="ins-week">
      {days.map((day) => (
        <div key={day} className="ins-day">
          <div className="ins-day-head">{new Date(day + "T12:00:00").toLocaleDateString([], { weekday: "short", day: "numeric" })}</div>
          <div className="ins-day-body">
            {items
              .filter((i) => i.type === "commitment" && localDate(i.start) === day)
              .map((i) => (
                <div
                  key={i.id}
                  className={`ins-block commitment ${i.excluded || i.blocking === false ? "ignored" : ""}`}
                  style={i.all_day ? { top: 0, height: "100%" } : { top: `${top(i.start)}%`, height: `${height(i.start, i.end)}%` }}
                  title={`${i.title}${i.all_day ? " (all day)" : ` ${clockOf(i.start)}–${clockOf(i.end)}`}${i.excluded ? " · ignored for scheduling" : ""}`}
                >
                  {i.all_day ? "" : i.title}
                </div>
              ))}
            {(highlight ?? [])
              .filter((c) => localDate(c.start) === day)
              .map((c, i) => (
                <div key={`h${i}`} className="ins-block alt" style={{ top: `${top(c.start)}%`, height: `${height(c.start, c.end)}%` }} title={clockOf(c.start)} />
              ))}
            {items
              .filter((i) => i.type === "session" && localDate(i.start) === day && !(highlight && i.plan_id === plan.id))
              .map((i) => (
                <div
                  key={i.id}
                  className={`ins-block session act-${(i.activity ?? "x").replace(/[^a-z]/g, "")} ${i.suggested ? "suggested" : ""} ${i.tentative ? "tentative" : ""} ${i.locked ? "locked" : ""}`}
                  style={{ top: `${top(i.start)}%`, height: `${height(i.start, i.end)}%` }}
                  title={`${i.title} ${clockOf(i.start)}${i.suggested ? " (suggested)" : ""}${i.tentative ? " (tentative: no forecast yet)" : ""}${i.weather_ok_fraction != null ? ` · weather OK in ${pct(i.weather_ok_fraction)} of scenarios` : ""}`}
                >
                  {i.title}
                </div>
              ))}
          </div>
        </div>
      ))}
    </div>
  );
}

// ── 3. Preference dashboard ────────────────────────────────────────────────

export function PreferenceDashboard({ locationId, goalId, activity }: { locationId: number | null; goalId: number | null; activity: string }) {
  const learned = useLoad<Learned>(() => api.learned(activity, locationId ?? undefined), [activity, locationId]);
  const [cal, setCal] = useState<Calibration | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmReset, setConfirmReset] = useState(false);

  const next = async () => {
    if (!locationId || !goalId) return;
    setBusy(true);
    setError(null);
    try {
      setCal(await api.calibration(locationId, goalId));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const answer = async (c: Comparison, choice: "a" | "b" | "skip") => {
    setBusy(true);
    try {
      await api.answerComparison(c.id, choice);
      learned.reload();
      await next();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };
  const l = learned.data;
  return (
    <div className="ins-grid">
      <Panel title="Which would you pick?" subtitle="Two real windows from your forecast, chosen to teach Sunpocket the most.">
        {!cal && (
          <button className="primary-button" disabled={busy || !locationId || !goalId} onClick={next}>
            {busy ? "Finding a good question…" : l && l.calibration.answered > 0 ? "Keep going" : "Start (about 1 minute)"}
          </button>
        )}
        {error && <Note tone="error">{error}</Note>}
        {cal?.done && <Note>{cal.reason}</Note>}
        {cal?.comparison && (
          <>
            <div className="ins-ab">
              <ChoiceCard w={cal.comparison.a} label="A" disabled={busy} onPick={() => answer(cal.comparison!, "a")} />
              <ChoiceCard w={cal.comparison.b} label="B" disabled={busy} onPick={() => answer(cal.comparison!, "b")} />
            </div>
            <div className="ins-ab-foot">
              <span>
                Question {cal.progress.answered + 1} of up to {cal.progress.max}
                {cal.comparison.focus_label && ` · mainly about: ${cal.comparison.focus_label.toLowerCase()}`}
                {cal.comparison.focus === "time_of_day" && " · mainly about: time of day"}
              </span>
              <button className="text-button" disabled={busy} onClick={() => answer(cal.comparison!, "skip")}>
                Can't decide
              </button>
            </div>
          </>
        )}
      </Panel>

      <Panel
        title="What Sunpocket has learned"
        subtitle={l ? `${l.observations.comparisons} comparisons · ${l.observations.rewards} session outcomes · ${l.ranker_active ? "personal ranking on" : "using your settings until you give feedback"}` : undefined}
      >
        {learned.error && <Note tone="error">{learned.error}</Note>}
        {l && (
          <>
            <WeightBars features={l.features.filter((f) => f.group === "weather")} title="Weather" />
            <WeightBars features={l.features.filter((f) => f.group === "time")} title="Start time" />
            <Note>
              Bars: learned weight with a 95 % interval (wider = less sure). Tick: what your settings implied. Model: {l.model}. Feedback that never arrives is not treated as a dislike.
            </Note>
            <div className="ins-row-actions">
              {confirmReset ? (
                <>
                  <span>Forget everything learned for {l.activity}?</span>
                  <button
                    className="text-button danger"
                    onClick={async () => {
                      await api.resetLearned(l.activity);
                      setConfirmReset(false);
                      setCal(null);
                      learned.reload();
                    }}
                  >
                    Forget
                  </button>
                  <button className="text-button" onClick={() => setConfirmReset(false)}>
                    Keep
                  </button>
                </>
              ) : (
                <button className="text-button" onClick={() => setConfirmReset(true)} disabled={l.observations.total === 0}>
                  Reset learning
                </button>
              )}
            </div>
          </>
        )}
      </Panel>
    </div>
  );
}

function ChoiceCard({ w, label, onPick, disabled }: { w: ComparisonWindow; label: string; onPick: () => void; disabled: boolean }) {
  return (
    <button className="ins-choice" onClick={onPick} disabled={disabled}>
      <span className="ins-choice-label">{label}</span>
      <strong>{dayOf(w.start)}</strong>
      <span className="ins-choice-time">
        {clockOf(w.start)}–{clockOf(w.end)}
      </span>
      {w.condition_icon && <img src={w.condition_icon.startsWith("//") ? `https:${w.condition_icon}` : w.condition_icon} alt="" />}
      <ul>
        <li>{w.feelslike_c == null ? "—" : `${Math.round(w.feelslike_c)}°C feels like`}</li>
        <li>{w.chance_of_rain == null ? "—" : `${w.chance_of_rain}% rain`}</li>
        <li>{w.wind_kph == null ? "—" : `${Math.round(w.wind_kph)} km/h wind`}</li>
      </ul>
      <span className="ins-choice-cta">I'd pick this</span>
    </button>
  );
}

function WeightBars({ features, title }: { features: Learned["features"]; title: string }) {
  const lo = Math.min(0, ...features.map((f) => f.ci95[0]), ...features.map((f) => f.prior_weight));
  const hi = Math.max(0.1, ...features.map((f) => f.ci95[1]), ...features.map((f) => f.prior_weight));
  const pos = (v: number) => `${((v - lo) / (hi - lo)) * 100}%`;
  return (
    <div className="ins-weights">
      <div className="ins-subhead">{title}</div>
      {features.map((f) => (
        <div key={f.name} className="ins-weight">
          <span>{f.label}</span>
          <div className="ins-weight-track">
            <i className="zero" style={{ left: pos(0) }} />
            <i className="ci" style={{ left: pos(f.ci95[0]), width: `calc(${pos(f.ci95[1])} - ${pos(f.ci95[0])})` }} />
            <i className="mean" style={{ left: pos(f.weight) }} />
            <i className="prior" style={{ left: pos(f.prior_weight) }} title={`From your settings: ${f.prior_weight.toFixed(2)}`} />
          </div>
          <small>{f.change === 0 ? "" : f.change > 0 ? "▲" : "▼"}</small>
        </div>
      ))}
    </div>
  );
}

// ── 4. Schedule-risk dashboard ─────────────────────────────────────────────

export function RiskDashboard({ plan, onProposed }: { plan: Plan | null; onProposed: (p: Plan) => void }) {
  const risk = useLoad<PlanRisk | null>(() => (plan ? api.planRisk(plan.id) : Promise.resolve(null)), [planKey(plan)]);
  const [solvers, setSolvers] = useState<SolverRow[] | null>(null);
  const [replan, setReplan] = useState<ReplanResult | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (!plan) return <Note>Make a plan first.</Note>;
  const r = risk.data;
  return (
    <div className="ins-grid">
      <Panel title="Will the weather let you hit your goal?" subtitle={r && r.available ? `${r.members} ensemble scenarios · ${r.model} · CVaR at α = ${r.alpha}` : undefined}>
        {risk.loading && <Note>Evaluating scenarios…</Note>}
        {risk.error && <Note tone="error">{risk.error}</Note>}
        {r && !r.available && <Note tone="warn">{r.reason}</Note>}
        {r && r.available && (
          <>
            <div className="ins-stats">
              <Stat label="Goal met in" value={pct(r.p_goal_met)} hint="of ensemble scenarios (not a calibrated probability)" />
              <Stat label="Expected weather-OK sessions" value={`${num(r.expected_sessions_ok, 1)} / ${r.target}`} />
              <Stat label="Bad-case shortfall" value={num(r.cvar, 1)} hint={`CVaR: avg. of worst ${Math.round((1 - r.alpha) * 100)} %`} />
            </div>
            <div className="ins-subhead">How many sessions stay within your weather limits</div>
            <div className="ins-dist">
              {Array.from({ length: r.target + 1 }, (_, n) => {
                const d = r.sessions_ok_distribution.find((x) => x.sessions === n);
                return (
                  <div key={n} className="ins-dist-col">
                    <div className="bar" style={{ height: `${(d?.probability ?? 0) * 100}%` }} title={`${d?.members ?? 0} of ${r.members} scenarios`} />
                    <span>{n}</span>
                  </div>
                );
              })}
            </div>
            <div className="ins-subhead">Per session</div>
            {r.sessions.map((s) => (
              <div key={s.session_id} className="ins-runrisk">
                <span>
                  {s.when}
                  {s.tentative && <em> tentative</em>}
                </span>
                <div className="ins-meter">
                  <i style={{ width: pct(s.p_feasible ?? 0) }} />
                </div>
                <strong>{pct(s.p_feasible)}</strong>
                <small>
                  {s.feelslike_c_q10_50_90 && `${Math.round(s.feelslike_c_q10_50_90[0])}–${Math.round(s.feelslike_c_q10_50_90[2])}°C`}
                  {s.precip_mm_per_h_q10_50_90 && ` · up to ${num(s.precip_mm_per_h_q10_50_90[2], 1)} mm/h`}
                </small>
              </div>
            ))}
            <Note>Percentages are frequencies across ensemble members (equal weight each), not calibrated probabilities. {r.attribution}.</Note>
          </>
        )}
      </Panel>

      <Panel
        title="Re-check with the latest forecast"
        subtitle="Rolling-horizon replanning. A new version is only proposed when it is clearly better or a session became unsafe."
        action={
          <button
            className="text-button"
            disabled={busy !== null || plan.status === "superseded"}
            onClick={async () => {
              setBusy("replan");
              setError(null);
              try {
                setReplan(await api.replan(plan.id, plan.version));
              } catch (e) {
                setError((e as Error).message);
              } finally {
                setBusy(null);
              }
            }}
          >
            {busy === "replan" ? "Checking…" : "Check now"}
          </button>
        }
      >
        {error && <Note tone="error">{error}</Note>}
        {replan && (
          <div className="ins-replan">
            <strong>{replan.decision === "proposed" ? "A better plan is ready" : "Your plan still holds"}</strong>
            <p>{replan.reason}</p>
            {replan.comparison && (
              <ul>
                <li>Objective change: {num(replan.comparison.objective_difference, 3)}</li>
                <li>Expected utility change: {num(replan.comparison.expected_utility_difference, 3)}</li>
                {replan.comparison.cvar_difference != null && <li>Bad-case shortfall change: {num(replan.comparison.cvar_difference, 2)}</li>}
                {replan.comparison.weather_risk_difference && <li>All-OK scenarios change: {pct(replan.comparison.weather_risk_difference.p_goal_met, 1)}</li>}
                <li>Sessions that would move: {replan.comparison.modified_sessions}</li>
              </ul>
            )}
            {[...replan.safety_violations, ...replan.conflicts].map((v) => (
              <Note key={v.session_id} tone="warn">
                {v.when}: {v.violations.join("; ")}
              </Note>
            ))}
            {replan.plan && (
              <button className="primary-button" onClick={() => onProposed(replan.plan!)}>
                Review the new plan
              </button>
            )}
          </div>
        )}
      </Panel>

      <Panel
        title="How the scheduler compares"
        subtitle="Every solver on this plan's real candidates, scored the same way."
        action={
          !solvers && (
            <button
              className="text-button"
              disabled={busy !== null}
              onClick={async () => {
                setBusy("solvers");
                try {
                  setSolvers((await api.planSolvers(plan.id)).solvers);
                } catch (e) {
                  setError((e as Error).message);
                } finally {
                  setBusy(null);
                }
              }}
            >
              {busy === "solvers" ? "Running…" : "Run comparison"}
            </button>
          )
        }
      >
        {solvers && (
          <div className="ins-table-wrap">
            <table className="ins-table">
              <thead>
                <tr>
                  <th>Solver</th>
                  <th>Sessions</th>
                  <th>Score</th>
                  <th>Exp. utility</th>
                  <th>Exp. OK</th>
                  <th>CVaR</th>
                  <th>ms</th>
                </tr>
              </thead>
              <tbody>
                {solvers.map((s) => (
                  <tr key={s.solver} className={s.available ? "" : "na"}>
                    <td title={s.label}>{s.label.split(" (")[0]}</td>
                    {s.available ? (
                      <>
                        <td>{s.scheduled}</td>
                        <td>{num(s.utility)}</td>
                        <td>{num(s.expected_utility)}</td>
                        <td>{num(s.expected_feasible_sessions, 1)}</td>
                        <td>{num(s.cvar, 2)}</td>
                        <td>{num(s.runtime_ms, 0)}</td>
                      </>
                    ) : (
                      <td colSpan={6}>{s.reason}</td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </div>
  );
}

// ── 5. Recommendation explanations ─────────────────────────────────────────

export function ExplainDashboard({ plan }: { plan: Plan | null }) {
  const ex = useLoad<PlanExplain | null>(() => (plan ? api.planExplain(plan.id) : Promise.resolve(null)), [planKey(plan)]);
  const [whatIf, setWhatIf] = useState<Record<number, WhatIf | "loading" | string>>({});
  if (!plan) return <Note>Make a plan first.</Note>;
  const e = ex.data;
  const bySession = new Map(plan.sessions.map((s) => [s.id, s]));
  return (
    <div className="ins-grid">
      <Panel title="Why these times" subtitle={`Ranked by ${plan.ranker.name === "bayes-pairwise-ts" ? "your learned preferences" : "your settings"}; scheduled by CP-SAT.`}>
        {ex.error && <Note tone="error">{ex.error}</Note>}
        {e?.sessions.map((s) => {
          const ps = bySession.get(s.session_id);
          const pref = ps?.preference;
          return (
            <div key={s.session_id} className="ins-why">
              <div className="ins-why-head">
                <strong>{s.when}</strong>
                <span>
                  rank {s.rank ?? "—"}
                  {s.locked && " · locked by you"}
                  {s.tentative && " · tentative"}
                </span>
              </div>
              {s.explanation && <p>{s.explanation}</p>}
              {s.utility && (
                <div className="ins-contrib">
                  {s.utility.components.map((c) => (
                    <div key={c.name}>
                      <span>{c.label}</span>
                      <i style={{ width: `${Math.min(c.contribution * 100 * 2, 100)}%` }} />
                      <small>+{c.contribution.toFixed(2)}</small>
                    </div>
                  ))}
                </div>
              )}
              {pref && (
                <Note>
                  Learned model: utility {pref.mean.toFixed(2)} ± {pref.sd.toFixed(2)}
                  {pref.explored && pref.sampled != null && ` · exploring (sampled ${pref.sampled.toFixed(2)})`}
                </Note>
              )}
            </div>
          );
        })}
      </Panel>

      <Panel title="Why not other times" subtitle="Higher-ranked windows the scheduler left out, and what forcing one in would do.">
        {e?.higher_ranked_not_selected.length === 0 && <Note>Your plan already uses the top-ranked windows that fit together.</Note>}
        {e?.higher_ranked_not_selected.map((h) => {
          const w = whatIf[h.candidate_id];
          return (
            <div key={h.candidate_id} className="ins-whynot">
              <div>
                <strong>{h.when}</strong> <span>rank {h.rank}</span>
                <p>{h.reason}</p>
              </div>
              {!w && (
                <button
                  className="text-button"
                  onClick={async () => {
                    setWhatIf((m) => ({ ...m, [h.candidate_id]: "loading" }));
                    try {
                      const r = await api.whatIf(plan.id, h.candidate_id);
                      setWhatIf((m) => ({ ...m, [h.candidate_id]: r }));
                    } catch (err) {
                      setWhatIf((m) => ({ ...m, [h.candidate_id]: (err as Error).message }));
                    }
                  }}
                >
                  What if?
                </button>
              )}
              {w === "loading" && <Note>Re-solving…</Note>}
              {typeof w === "string" && w !== "loading" && <Note tone="error">{w}</Note>}
              {w && typeof w === "object" && (
                <div className="ins-whatif">
                  {!w.feasible ? (
                    <p>{w.reason ?? "Not feasible with your other sessions and rules."}</p>
                  ) : (
                    <ul>
                      <li>
                        Sessions: {w.goal?.with_this_time} of {w.goal?.target} (now {w.goal?.baseline_scheduled})
                      </li>
                      <li>Objective change: {num(w.objective_difference, 3)}</li>
                      {w.weather_risk?.with_this_time.available && (
                        <li>
                          All-OK scenarios: {pct(w.weather_risk.baseline.p_goal_met)} → {pct(w.weather_risk.with_this_time.p_goal_met)}
                        </li>
                      )}
                      {w.required_changes && (
                        <li>
                          Would drop {w.required_changes.removed.map((r) => r.when).join(", ") || "nothing"}
                          {w.required_changes.added.length > 0 && `; add ${w.required_changes.added.map((r) => r.when).join(", ")}`}
                        </li>
                      )}
                    </ul>
                  )}
                </div>
              )}
            </div>
          );
        })}
        {e && e.ineligible_examples.length > 0 && (
          <>
            <div className="ins-subhead">Ruled out by your hard limits</div>
            {e.ineligible_examples.slice(0, 4).map((x) => (
              <Note key={x.candidate_id}>
                {x.when}: {x.violations.join("; ")}
              </Note>
            ))}
          </>
        )}
      </Panel>

      <Panel title="How the schedule was optimized">
        {e?.optimization && (
          <div className="ins-opt">
            <Stat label="Solver" value={e.optimization.solver} hint={e.optimization.status} />
            <Stat label="Sessions" value={`${e.optimization.selected} / ${e.optimization.target}`} hint={e.optimization.shortfall ? `${e.optimization.shortfall} couldn't fit` : "goal met"} />
            <Stat label="Proven best" value={e.optimization.details.lexicographic_optimal ? "Yes" : e.optimization.details.lexicographic_optimal === false ? "Not proven" : "—"} hint="sessions first, then quality" />
            <ul className="ins-stages">
              {(e.optimization.details.stages ?? []).map((st) => (
                <li key={st.stage}>
                  {st.stage}: {st.status} ({num(st.runtime_ms, 0)} ms)
                </li>
              ))}
              <li>Weather risk: {String(e.optimization.details.risk_model ?? "—")}</li>
              <li>Greedy baseline: {e.optimization.greedy_baseline.selected} sessions</li>
            </ul>
          </div>
        )}
        {e?.notes && <Note>{e.notes}</Note>}
      </Panel>
    </div>
  );
}

// ── Completion prompt (feedback) ───────────────────────────────────────────

export function CompletionPrompt({ plan, onDone }: { plan: Plan | null; onDone: () => void }) {
  const [hidden, setHidden] = useState<Set<number>>(new Set());
  const [error, setError] = useState<string | null>(null);
  if (!plan || plan.status !== "accepted") return null;
  const due = plan.sessions.filter((s) => Date.parse(s.start) < Date.now() && !s.outcome && !hidden.has(s.id));
  if (!due.length) return null;
  const s = due[0];
  const send = async (completed: boolean, reason?: "weather" | "calendar" | "other") => {
    try {
      await api.completion(s.id, completed, reason);
      setHidden((h) => new Set(h).add(s.id));
      onDone();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <div className="ins-completion">
      <strong>Did you do your {clockOf(s.start)} {(s.activity_label ?? "session").toLowerCase()}{dayOf(s.start) !== dayOf(new Date().toISOString()) ? ` on ${dayOf(s.start)}` : ""}?</strong>
      <div>
        <button className="primary-button" onClick={() => send(true)}>
          Yes, done
        </button>
        <button className="text-button" onClick={() => send(false, "weather")}>
          Skipped: weather
        </button>
        <button className="text-button" onClick={() => send(false, "calendar")}>
          Skipped: busy
        </button>
        <button className="text-button" onClick={() => send(false, "other")}>
          Skipped: other
        </button>
      </div>
      {error && <Note tone="error">{error}</Note>}
      <small>Your answer tunes future suggestions. Not answering is never counted against a time.</small>
    </div>
  );
}

// ── Insights hub ───────────────────────────────────────────────────────────

export type InsightsTab = "calendar" | "risk" | "why" | "preferences";

export function InsightsScreen({
  plan,
  locationId,
  goalId,
  activity,
  tab,
  setTab,
  onOpenPlan,
  exportPanel,
}: {
  plan: Plan | null;
  locationId: number | null;
  goalId: number | null;
  activity: string;
  tab: InsightsTab;
  setTab: (t: InsightsTab) => void;
  onOpenPlan: (p: Plan) => void;
  exportPanel?: React.ReactNode; // Google Calendar export of the accepted plan
}) {
  const tabs: { id: InsightsTab; label: string }[] = [
    { id: "calendar", label: "Calendar" },
    { id: "risk", label: "Risk" },
    { id: "why", label: "Why" },
    { id: "preferences", label: "Preferences" },
  ];
  return (
    <main className="page ins-page">
      <header className="page-intro">
        <p className="eyebrow">Insights</p>
        <h1>{{ calendar: "Your week, and other ways to plan it", risk: "Weather risk to your goal", why: "Why Sunpocket chose these times", preferences: "Your weather taste" }[tab]}</h1>
      </header>
      <div className="ins-tabs" role="tablist">
        {tabs.map((t) => (
          <button key={t.id} role="tab" aria-selected={tab === t.id} className={tab === t.id ? "on" : ""} onClick={() => setTab(t.id)}>
            {t.label}
          </button>
        ))}
      </div>
      {tab === "calendar" && (
        <>
          {exportPanel && <section className="ins-export">{exportPanel}</section>}
          <CalendarDashboard plan={plan} onAdopt={onOpenPlan} />
        </>
      )}
      {tab === "risk" && <RiskDashboard plan={plan} onProposed={onOpenPlan} />}
      {tab === "why" && <ExplainDashboard plan={plan} />}
      {tab === "preferences" && <PreferenceDashboard locationId={locationId} goalId={goalId} activity={activity} />}
    </main>
  );
}

export function RadarScreen({ locationId, locationName }: { locationId: number | null; locationName: string }) {
  return (
    <main className="page ins-page">
      <header className="page-intro">
        <p className="eyebrow">Live radar</p>
        <h1>{locationName ? `Rain around ${locationName}` : "Rain radar"}</h1>
      </header>
      <RadarDashboard locationId={locationId} locationName={locationName} />
    </main>
  );
}
