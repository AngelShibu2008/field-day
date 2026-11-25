"""Rolling-horizon replanning (MPC-inspired) and the background monitor.

replan(plan): fetch fresh weather → build a candidate plan with stability bonuses for the
accepted sessions (near-term ones weigh more) → compare with the current schedule evaluated on
the *new* forecast:

    value(schedule) = Σ utility (new snapshot) − P·shortfall − λ·CVaR_α(weather shortfall)
    improvement     = value(new) − value(current)

A new version is proposed only if improvement > REPLAN_IMPROVEMENT_THRESHOLD, or if a current
session now breaks a hard limit (safety). Otherwise the candidate plan is discarded and the
decision is logged. Accepted plans and calendar events are never changed here: the result is at
most a *proposed* plan the user must accept. Locked sessions that became unsafe are kept and
reported as conflicts needing a decision.

Concurrency: each request names the plan version it saw (`expected_version`) and may carry an
idempotency key; a repeated key returns the first result; a stale version gets 409.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from ..config import get_settings
from ..db import SessionLocal
from ..models import Plan, RecommendationImpression, ReplanningEvent, RiskEvaluation, User
from . import ensemble, explain, optimizer, risk
from .planner import build_plan, diff_plans, goals_of, group_of, load_preferences, plan_rules

log = logging.getLogger(__name__)


class ReplanConflict(Exception):
    pass


def expected_score(c: Any) -> float:
    """Posterior-mean utility (not the Thompson sample) so exploration never looks like improvement."""
    pref = (c.display or {}).get("preference") or {}
    return float(pref.get("mean", c.score or 0.0))


def _scenario_model(db, plan: Plan, cands: list[Any]) -> Any:
    """Scenario model from the snapshot stored with the new plan's candidates."""
    s = get_settings()
    if not cands or not all("scenario_q" in (c.display or {}) for c in cands):
        return None
    M = len(cands[0].display["scenario_q"])
    lam, _ = risk.profile_params(plan.profile or "balanced")
    return optimizer.ScenarioModel({c.id: [1 if v == 1 else 0 for v in c.display["scenario_q"]] for c in cands}, M,
                                   s.cvar_alpha, lam, utilities={c.id: c.display.get("scenario_u") or [0.0] * M for c in cands})


def schedule_metrics(db, plan: Plan, keys: list[int], by_id: dict[int, Any], target: int,
                     kept_bonus: dict[int, float], accepted_keys: set[int]) -> dict[str, Any]:
    """Exact metrics on the new forecast: expected utility (posterior mean), CVaR, modification cost."""
    cands = [by_id[k] for k in keys]
    pool = [optimizer.OptCandidate(c.id, c.start_epoch, c.end_epoch, c.display["local_date"],
                                   min(max(expected_score(c), 0.0), 1.0), False, None, None, c.eligible,
                                   group_of(plan, c)) for c in cands]
    scen = _scenario_model(db, plan, cands)
    ev = optimizer.evaluate(keys, pool, target, scen)
    lam = scen.weight if scen is not None else 0.0
    mod_cost = sum(v for k, v in kept_bonus.items() if k not in keys)
    modified = len(accepted_keys - set(keys))
    value = ev["utility"] - lam * (ev.get("cvar") or 0.0) - mod_cost
    return {**ev, "modification_cost": round(mod_cost, 6), "modified_sessions": modified, "value": round(value, 6),
            "risk_weight": lam}


def discard(db, plan: Plan) -> None:
    for model in (RecommendationImpression, RiskEvaluation):
        for row in db.scalars(select(model).where(model.plan_id == plan.id)):
            db.delete(row)
    db.delete(plan)


def replan(db, user: User, plan: Plan, *, trigger: str = "manual", expected_version: int | None = None,
           idempotency_key: str | None = None, allow_lock_repair: bool = False,
           refresh_weather: bool = True) -> dict[str, Any]:
    s = get_settings()
    if idempotency_key:
        prior = db.scalar(select(ReplanningEvent).where(ReplanningEvent.user_id == user.id,
                                                        ReplanningEvent.idempotency_key == idempotency_key))
        if prior is not None:
            return event_out(prior, replayed=True)
    if plan.status == "superseded":
        raise ReplanConflict("This plan was replaced by a newer version; replan the current one.")
    if expected_version is not None and expected_version != plan.version:
        raise ReplanConflict(f"Plan is at version {plan.version}, not {expected_version}.")
    with _lock(plan.id):
        now = datetime.now(timezone.utc).timestamp()
        new = build_plan(db, user, plan.location, plan.goal, parent=plan, status="proposed", force_refresh=refresh_weather,
                         goals=[g for g in goals_of(plan) if g.active] or [plan.goal],
                         profile=plan.profile or "balanced", allow_lock_repair=allow_lock_repair)
        by_window = {(c.goal_id or new.goal_id, c.start_epoch, c.end_epoch): c for c in new.candidates}
        by_id = {c.id: c for c in new.candidates}
        violations, conflicts, current_ids = [], [], []
        for sess in sorted(plan.sessions, key=lambda x: x.candidate.start_epoch):
            c = sess.candidate
            if c.start_epoch <= now:
                continue
            nc = by_window.get((sess.goal_id or c.goal_id or plan.goal_id, c.start_epoch, c.end_epoch))
            if nc is None or not nc.eligible:
                item = {"session_id": sess.id, "when": explain.when(c.display), "locked": sess.locked,
                        "violations": (nc.violations if nc is not None else ["no longer in your availability"])}
                (conflicts if sess.locked else violations).append(item)
                if sess.locked and nc is not None:
                    current_ids.append(nc.id)
                continue
            current_ids.append(nc.id)
        past_ids = [x.candidate_id for x in new.sessions if x.candidate.start_epoch <= now]
        target = plan_rules(new)
        _, beta = risk.profile_params(plan.profile or "balanced")
        accepted = {k for k in current_ids}
        kept_bonus = {k: risk.stability_bonus((by_id[k].start_epoch - now) / 3600, beta) for k in accepted} if plan.status == "accepted" else {}
        original = schedule_metrics(db, new, current_ids + past_ids, by_id, target, kept_bonus, accepted)
        proposed_keys = [x.candidate_id for x in new.sessions]
        proposed = schedule_metrics(db, new, proposed_keys, by_id, target, kept_bonus, accepted)
        improvement = round(proposed["value"] - original["value"], 4)
        closes_gap = proposed["shortfall"] < original["shortfall"]
        propose = bool(violations) or closes_gap or (proposed["shortfall"] == original["shortfall"]
                                                     and improvement > s.replan_improvement_threshold)
        new.changes = diff_plans(plan, new)
        same = all(ch["type"] == "unchanged" for ch in new.changes)
        if same and not violations:
            propose = False
        comparison = {
            "original": original, "proposed": proposed,
            "objective_difference": improvement,
            "expected_utility_difference": round(proposed["utility"] - original["utility"], 4),
            "cvar_difference": None if original.get("cvar") is None else round(proposed["cvar"] - original["cvar"], 4),
            "weather_risk_difference": None if original.get("p_goal_met") is None else
                {"p_goal_met": round(proposed["p_goal_met"] - original["p_goal_met"], 4),
                 "expected_feasible_sessions": round(proposed["expected_feasible_sessions"] - original["expected_feasible_sessions"], 4)},
            "modified_sessions": proposed["modified_sessions"],
            "reasons": [c.get("reason") for c in new.changes if c.get("reason")],
            "goal_gap_closed": closes_gap,
        }
        decision = "proposed" if propose else "not_worth_it"
        if conflicts:
            new.notes = ((new.notes or "") + " " + " ".join(
                f"Your locked run {c['when']} now breaks a limit ({'; '.join(c['violations'])}). Keep it or move it?" for c in conflicts)).strip()
        details = {"comparison": comparison, "conflicts": conflicts, "changes": new.changes if propose else None}
        proposed_id = new.id if propose else None
        if not propose:
            discard(db, new)
        ev = ReplanningEvent(user_id=user.id, plan_id=plan.id, plan_version=plan.version, trigger=trigger,
                             idempotency_key=idempotency_key, improvement=improvement,
                             threshold=s.replan_improvement_threshold, safety_violations=violations,
                             proposed_plan_id=proposed_id, decision=decision, details=details)
        db.add(ev)
        db.commit()
        return event_out(ev)


def event_out(ev: ReplanningEvent, replayed: bool = False) -> dict[str, Any]:
    reason = {
        "proposed": "A current run now breaks a hard limit." if ev.safety_violations else
                    "The new schedule fits more of your goal." if ((ev.details or {}).get("comparison") or {}).get("goal_gap_closed") else
                    f"The new schedule is better by {ev.improvement:.3f} (threshold {ev.threshold}).",
        "not_worth_it": f"Keeping your plan: the best change would improve it by {ev.improvement:.3f}, below the threshold {ev.threshold}.",
    }.get(ev.decision, ev.decision)
    return {"event_id": ev.id, "decision": ev.decision, "proposed_plan_id": ev.proposed_plan_id, "improvement": ev.improvement,
            "threshold": ev.threshold, "safety_violations": ev.safety_violations,
            "conflicts": (ev.details or {}).get("conflicts", []), "trigger": ev.trigger, "reason": reason,
            "comparison": (ev.details or {}).get("comparison"),
            "replayed": replayed, "created_at": ev.created_at.isoformat() if ev.created_at else None}


# ── Concurrency: one replan per plan at a time (process-local) ─────────────

_locks: dict[int, threading.Lock] = {}
_guard = threading.Lock()


class _lock:
    def __init__(self, plan_id: int):
        with _guard:
            self.lock = _locks.setdefault(plan_id, threading.Lock())

    def __enter__(self):
        if not self.lock.acquire(timeout=30):
            raise ReplanConflict("Another replan of this plan is running; try again shortly.")

    def __exit__(self, *exc):
        self.lock.release()


# ── Monitoring frequency and background worker ─────────────────────────────


def monitor_interval_seconds(next_start: float | None, now: float) -> int:
    """How often to re-check a plan: every 15 min within 3 h of a run, hourly within a day, else
    REPLAN_INTERVAL_SECONDS (never more often than every 15 minutes, to respect provider limits)."""
    base = get_settings().replan_interval_seconds
    if next_start is None:
        return max(base, 900)
    hours = (next_start - now) / 3600
    if hours <= 3:
        return 900
    if hours <= 24:
        return max(min(3600, base), 900)
    return max(base, 900)


_last_check: dict[int, float] = {}


def tick(now: float | None = None) -> list[dict[str, Any]]:
    """One background pass over accepted plans whose check interval has elapsed."""
    now = now or datetime.now(timezone.utc).timestamp()
    results = []
    with SessionLocal() as db:
        for plan in db.scalars(select(Plan).where(Plan.status == "accepted")):
            upcoming = [x.candidate.start_epoch for x in plan.sessions if x.candidate.start_epoch > now]
            interval = monitor_interval_seconds(min(upcoming) if upcoming else None, now)
            if not upcoming or now - _last_check.get(plan.id, 0) < interval:
                continue
            _last_check[plan.id] = now
            user = db.get(User, plan.user_id)
            try:
                results.append(replan(db, user, plan, trigger="schedule", expected_version=plan.version))
            except Exception as exc:  # provider down etc.: log and try next time
                db.rollback()
                log.warning("Background replan of plan %s failed: %s", plan.id, type(exc).__name__)
    return results


def calendar_tick(now: float | None = None) -> list[dict[str, Any]]:
    """Re-sync connected Google Calendars whose last sync is older than CALENDAR_SYNC_INTERVAL_SECONDS.
    Changes trigger conflict detection and (proposed, never applied) calendar replans."""
    from ..models import CalendarConnection, as_utc
    from . import calendar_sync

    s = get_settings()
    now = now or datetime.now(timezone.utc).timestamp()
    out = []
    with SessionLocal() as db:
        for conn in db.scalars(select(CalendarConnection).where(CalendarConnection.status == "connected")):
            last = as_utc(conn.last_sync_at).timestamp() if conn.last_sync_at else 0
            if now - last < s.calendar_sync_interval_seconds:
                continue
            user = db.get(User, conn.user_id)
            try:
                r = calendar_sync.sync_now(db, user)
                out.append({"user_id": user.id, "changed": r["changed"], "conflicts": len(r["conflicts"])})
            except Exception as exc:  # the last snapshot is kept; try again next interval
                db.rollback()
                log.warning("Background calendar sync for user %s failed: %s", conn.user_id, type(exc).__name__)
    return out


def start_worker(stop: threading.Event) -> threading.Thread:
    def loop():
        while not stop.wait(60):
            for job in (tick, calendar_tick):
                try:
                    job()
                except Exception:
                    log.exception("background %s failed", job.__name__)

    t = threading.Thread(target=loop, name="replan-worker", daemon=True)
    t.start()
    return t
