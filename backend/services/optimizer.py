"""Schedule optimization with OR-Tools CP-SAT, a greedy baseline, and an independent validator.

Decision variables: one Boolean xᵢ per candidate window i. Times are **integer seconds** from
the earliest busy start; the validator uses the same half-open intervals, so the model and the
validator can never disagree about an overlap (no minute rounding).

Hard (mandatory) constraints — never relaxed:
    NoOverlap{ busyᵢ = [start − prep − travel, end + travel) : xᵢ }          buffers, no overlap
    NoOverlap{ [startᵢ, endᵢ + recovery) : xᵢ }                               recovery
    Σ_{i on day d} xᵢ ≤ max_per_day                                           daily limit
    eligibility: only windows that passed every hard weather/daylight/calendar limit are offered
User locks: xᵢ = 1. Locks are never dropped automatically; mutually incompatible locks (or locks
over the daily limit) are reported as structured conflicts and the request stops there, unless
the caller explicitly sets `repair_locks`, which solves a separate max-cardinality problem
(see `repair_locks`). A lock on a window that now breaks a weather limit is kept and reported
as `locked_unsafe` (needs the user's decision).
Relaxable: the weekly goal (slack s = unmet sessions) and every soft preference (utility).

Objectives
    goal_first (default, lexicographic):
        stage 1  maximize Σ xᵢ  (≡ minimize shortfall s)                  → s*
        stage 2  fix Σ xᵢ ≥ target − s*, maximize  U(x) − λ·CVaR(x) − C(x)
        Goal completion has absolute priority over utility, weather risk and stability.
        `lexicographic_optimal` is True only if stage 1 was proven optimal (and stage 2 too).
    tradeoff:
        maximize  U(x) − w·s − λ·CVaR(x) − C(x)     (w = shortfall_weight, utility per session)
        A configurable trade-off: a large λ may accept one fewer session for robustness.
    U(x) = Σ gᵢxᵢ, gᵢ = score (or expected scenario utility) + stability bonus.
    CVaR over scenarios w with probabilities p_w (uniform 1/M unless given):
        L_w ≥ target − Σ q_iw xᵢ, L_w ≥ 0,  z_w ≥ L_w − η, z_w ≥ 0
        CVaR = η + Σ p_w z_w / (1 − α)
    Integer scaling: utilities × SCALE (10⁶); scenario weights as integers (1 each when uniform,
    else round(p_w·10⁴)); the CVaR coefficient round(SCALE·λ/(1−α)) — exact for α = 0.9.
    η and L_w are integers (losses count sessions), so the integer η is exact.

A note on the earlier single-objective model (gain − 1001·s): a penalty larger than one
window's gain does NOT make session count dominate — e.g. target 3, two windows of utility 1.0
(2000 − 1001 = 999) beat three windows of utility 0 (0 − 0 = 0). That model is kept only as
the `penalty` baseline for comparisons and tests.
"""

from __future__ import annotations

import logging
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from ortools.sat.python import cp_model

log = logging.getLogger(__name__)

SCALE = 1_000_000
LEGACY_PENALTY = 1.001  # the old 1001/1000 penalty, used by the `penalty` comparison baseline
SHORTFALL_PENALTY = 1001  # kept for callers that valued schedules with it (per 1000 utility)


class OptimizerInputError(ValueError):
    pass


class LockConflictError(Exception):
    """Locked sessions can't all be kept; nothing was dropped. `conflicts` is structured."""

    def __init__(self, conflicts: list[dict[str, Any]]):
        super().__init__("; ".join(c["message"] for c in conflicts))
        self.conflicts = conflicts


@dataclass
class OptCandidate:
    key: int
    start_epoch: int
    end_epoch: int
    day: str  # local date, for daily limits
    score: float  # utility in [0, 1]
    forced: bool = False  # user lock
    busy_start: int | None = None  # defaults to start_epoch
    busy_end: int | None = None  # defaults to end_epoch
    eligible: bool = True  # passed every hard weather/daylight limit
    group: Any = None  # goal key for multi-activity plans (None = the single goal)

    @property
    def busy(self) -> tuple[int, int]:
        return (self.busy_start if self.busy_start is not None else self.start_epoch,
                self.busy_end if self.busy_end is not None else self.end_epoch)


@dataclass
class GroupRule:
    """Per-goal rules in a multi-activity plan. Recovery and the daily limit apply within the
    goal only (activity-specific); overlap applies across all goals (one person)."""

    target: int
    max_per_day: int | None = None
    recovery_minutes: int = 0
    weight: int = 1  # stage-1 priority weight (tiered by the planner)


@dataclass
class Constraints:
    target: int
    max_per_day: int | None = None  # None = unlimited
    recovery_minutes: int = 0
    horizon_start: int | None = None  # epoch seconds; sessions must start at/after
    horizon_end: int | None = None  # sessions must end at/before
    groups: dict[Any, GroupRule] | None = None  # multi-goal; overrides target/max_per_day/recovery

    def group_rules(self) -> dict[Any, GroupRule]:
        if self.groups:
            return self.groups
        return {None: GroupRule(self.target, self.max_per_day, self.recovery_minutes, 1)}

    @property
    def total_target(self) -> int:
        return sum(g.target for g in self.group_rules().values())


def multi(groups: dict[Any, GroupRule], horizon_start: int | None = None, horizon_end: int | None = None) -> Constraints:
    total = sum(g.target for g in groups.values())
    return Constraints(total, None, 0, horizon_start, horizon_end, groups)


@dataclass
class ScenarioModel:
    """Weather scenarios aligned across candidates: q[key][w] ∈ {0, 1}."""

    feasible: dict[int, list[int]]
    members: int
    alpha: float = 0.9
    weight: float = 0.0  # λ: utility units per session of CVaR
    probabilities: list[float] | None = None  # None = uniform 1/M (stated assumption)
    utilities: dict[int, list[float]] | None = None  # scenario utility (0 when washed out)

    def probs(self) -> list[float]:
        return self.probabilities or [1 / self.members] * self.members


@dataclass
class OptimizationResult:
    solver: str
    status: str
    selected: list[int]
    objective: float | None
    best_bound: float | None
    runtime_ms: float
    target: int
    shortfall: int
    reasons: list[str] = field(default_factory=list)
    dropped_locked: list[int] = field(default_factory=list)
    risk: dict[str, Any] | None = None
    mode: str = "goal_first"
    lexicographic_optimal: bool | None = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    lock_conflicts: list[dict[str, Any]] = field(default_factory=list)
    violations: list[dict[str, Any]] = field(default_factory=list)
    utility: float | None = None
    gap: float | None = None

    def as_dict(self) -> dict:
        return {
            "solver": self.solver, "status": self.status, "mode": self.mode, "selected": self.selected,
            "objective": self.objective, "best_bound": self.best_bound, "gap": self.gap,
            "runtime_ms": round(self.runtime_ms, 2), "target": self.target, "shortfall": self.shortfall,
            "utility": self.utility, "lexicographic_optimal": self.lexicographic_optimal, "stages": self.stages,
            "reasons": self.reasons, "dropped_locked": self.dropped_locked, "lock_conflicts": self.lock_conflicts,
            "violations": self.violations, "risk": self.risk,
        }


# ── Input validation ───────────────────────────────────────────────────────


def validate_inputs(cands: list[OptCandidate], rules: Constraints, risk: ScenarioModel | None = None,
                    bonus: dict[int, float] | None = None) -> None:
    errors: list[str] = []
    G = rules.group_rules()
    for gk, g in G.items():
        label = "" if gk is None else f"goal {gk}: "
        if not isinstance(g.target, int) or g.target < 0:
            errors.append(f"{label}target must be a non-negative integer (got {g.target!r})")
        if g.recovery_minutes is None or g.recovery_minutes < 0:
            errors.append(f"{label}recovery_minutes must be ≥ 0")
        if g.max_per_day is not None and g.max_per_day < 1:
            errors.append(f"{label}max_per_day must be ≥ 1 or None")
        if not isinstance(g.weight, int) or g.weight < 1:
            errors.append(f"{label}weight must be a positive integer")
    seen: set[int] = set()
    for c in cands:
        if c.group not in G:
            errors.append(f"candidate {c.key}: unknown goal {c.group!r}")
        if c.key in seen:
            errors.append(f"duplicate candidate key {c.key}")
        seen.add(c.key)
        for name in ("start_epoch", "end_epoch"):
            if not isinstance(getattr(c, name), int):
                errors.append(f"candidate {c.key}: {name} must be integer seconds")
        if c.end_epoch <= c.start_epoch:
            errors.append(f"candidate {c.key}: end must be after start")
        b0, b1 = c.busy
        if b0 > c.start_epoch or b1 < c.end_epoch:
            errors.append(f"candidate {c.key}: busy interval must contain the session")
        if not (isinstance(c.score, (int, float)) and math.isfinite(c.score) and 0 <= c.score <= 1):
            errors.append(f"candidate {c.key}: score must be a finite number in [0, 1] (got {c.score!r})")
    for k, v in (bonus or {}).items():
        if k not in seen or not math.isfinite(v) or v < 0:
            errors.append(f"bonus for {k} must be a finite non-negative number on a known candidate")
    if risk is not None:
        if not (0 < risk.alpha < 1) or risk.weight < 0 or risk.members < 1:
            errors.append("scenario model needs 0 < alpha < 1, weight ≥ 0, members ≥ 1")
        for k, row in risk.feasible.items():
            if len(row) != risk.members or any(v not in (0, 1) for v in row):
                errors.append(f"scenario row for {k} must have {risk.members} values in {{0, 1}}")
        if risk.probabilities is not None and (len(risk.probabilities) != risk.members
                                               or abs(sum(risk.probabilities) - 1) > 1e-6 or min(risk.probabilities) < 0):
            errors.append("scenario probabilities must be non-negative, one per member, and sum to 1")
        for k, row in (risk.utilities or {}).items():
            if len(row) != risk.members or any(not (0 <= u <= 1) for u in row):
                errors.append(f"scenario utilities for {k} must be {risk.members} values in [0, 1]")
    if errors:
        raise OptimizerInputError("; ".join(errors))


# ── Pairwise rules (shared by solver, greedy, validator) ───────────────────


def conflict(a: OptCandidate, b: OptCandidate, rules: Constraints) -> str | None:
    """Why `a` and `b` cannot both be scheduled, or None. Half-open intervals, in seconds.
    Overlap is checked across all goals; recovery only between sessions of the same goal."""
    (a0, a1), (b0, b1) = a.busy, b.busy
    if a0 < b1 and b0 < a1:
        return "overlap (including preparation and travel)"
    if a.group != b.group:
        return None
    g = rules.group_rules().get(a.group)
    rec = g.recovery_minutes if g else 0
    gap = rec * 60
    if a.start_epoch < b.end_epoch + gap and b.start_epoch < a.end_epoch + gap:
        return f"less than {rec} min recovery"
    return None


def _per_group_day(selected: list[OptCandidate]) -> dict[tuple[Any, str], list[int]]:
    out: dict[tuple[Any, str], list[int]] = defaultdict(list)
    for c in selected:
        out[(c.group, c.day)].append(c.key)
    return out


def validate_schedule(
    selected: list[OptCandidate], rules: Constraints, *, pool: list[OptCandidate] | None = None,
    calendar_busy: list[tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    """Independent structured check of a schedule. severity: error | needs_decision."""
    out: list[dict[str, Any]] = []

    def add(code: str, message: str, keys: list[int], severity: str = "error") -> None:
        out.append({"code": code, "message": message, "keys": keys, "severity": severity})

    keys = [c.key for c in selected]
    for k in {k for k in keys if keys.count(k) > 1}:
        add("duplicate", f"window {k} is scheduled more than once", [k])
    for c in selected:
        b0, b1 = c.busy
        if c.end_epoch <= c.start_epoch or b0 > c.start_epoch or b1 < c.end_epoch:
            add("interval", f"window {c.key} has an inconsistent interval", [c.key])
        if rules.horizon_start is not None and c.start_epoch < rules.horizon_start:
            add("horizon", f"window {c.key} starts before the planning horizon", [c.key])
        if rules.horizon_end is not None and c.end_epoch > rules.horizon_end:
            add("horizon", f"window {c.key} ends after the planning horizon", [c.key])
        if not c.eligible:
            if c.forced:
                add("locked_unsafe", f"locked window {c.key} breaks a hard weather or daylight limit", [c.key], "needs_decision")
            else:
                add("weather", f"window {c.key} breaks a hard weather or daylight limit", [c.key])
        for s, e in calendar_busy or []:
            if b0 < e and s < b1:
                add("calendar_conflict", f"window {c.key} overlaps a calendar commitment", [c.key])
                break
    for i, a in enumerate(selected):
        for b in selected[i + 1:]:
            why = conflict(a, b, rules)
            if why:
                add("overlap" if why.startswith("overlap") else "recovery", f"windows {a.key} and {b.key}: {why}", [a.key, b.key])
    G = rules.group_rules()
    for (gk, day), ks in _per_group_day(selected).items():
        lim = G[gk].max_per_day if gk in G else None
        if lim is not None and len(ks) > lim:
            add("daily_limit", f"{len(ks)} sessions on {day} (limit {lim})", ks)
    for gk, g in G.items():
        mine = [c for c in selected if c.group == gk]
        forced = sum(1 for c in mine if c.forced)
        if len(mine) > max(g.target, forced):
            add("too_many", f"{len(mine)} sessions exceed the goal of {g.target}", [c.key for c in mine])
    if pool is not None:
        chosen = set(keys)
        missing = [c.key for c in pool if c.forced and c.key not in chosen]
        if missing:
            add("lock_missing", f"locked windows {missing} are not in the schedule", missing)
    return out


def validate(selected: list[OptCandidate], rules: Constraints) -> list[str]:
    """Backward-compatible: messages of hard errors only."""
    return [v["message"] for v in validate_schedule(selected, rules) if v["severity"] == "error"]


def lock_conflicts(cands: list[OptCandidate], rules: Constraints) -> list[dict[str, Any]]:
    """Structured conflicts among user locks (pairwise rules and the daily limit)."""
    locked = sorted((c for c in cands if c.forced), key=lambda c: c.start_epoch)
    out = []
    for i, a in enumerate(locked):
        for b in locked[i + 1:]:
            why = conflict(a, b, rules)
            if why:
                out.append({"code": "lock_overlap" if why.startswith("overlap") else "lock_recovery",
                            "message": f"Locked windows {a.key} and {b.key} can't both happen: {why}.",
                            "keys": [a.key, b.key], "constraint": "mandatory"})
    G = rules.group_rules()
    for (gk, day), ks in _per_group_day(locked).items():
        lim = G[gk].max_per_day if gk in G else None
        if lim is not None and len(ks) > lim:
            out.append({"code": "lock_daily_limit",
                        "message": f"{len(ks)} locked sessions on {day} exceed your limit of {lim} per day.",
                        "keys": ks, "constraint": "mandatory"})
    return out


def repair_locks(cands: list[OptCandidate], rules: Constraints, time_limit: float = 5.0) -> tuple[set[int], dict[str, Any]]:
    """Explicitly authorized repair: the maximum-cardinality subset of locks that is feasible
    (pairwise rules + daily limit), ties broken toward higher scores. Returns keys to unlock."""
    locked = [c for c in cands if c.forced]
    m = cp_model.CpModel()
    keep = {c.key: m.new_bool_var(f"k{c.key}") for c in locked}
    for i, a in enumerate(locked):
        for b in locked[i + 1:]:
            if conflict(a, b, rules):
                m.add_bool_or([keep[a.key].Not(), keep[b.key].Not()])
    G = rules.group_rules()
    for (gk, _day), ks in _per_group_day(locked).items():
        lim = G[gk].max_per_day if gk in G else None
        if lim is not None:
            m.add(sum(keep[k] for k in ks) <= lim)
    m.maximize(sum((len(locked) * SCALE + round(c.score * SCALE)) * keep[c.key] for c in locked))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_workers = 1
    status = solver.solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {c.key for c in locked}, {"status": solver.status_name(status)}
    drop = {c.key for c in locked if not solver.value(keep[c.key])}
    return drop, {"status": solver.status_name(status), "optimal": status == cp_model.OPTIMAL, "unlocked": sorted(drop)}


# ── Objective helpers ──────────────────────────────────────────────────────


def scenario_losses(selected: list[int], risk: ScenarioModel, target: int | Constraints,
                    groups_of: dict[int, Any] | None = None) -> list[int]:
    """Per scenario: Σ_goals max(0, target_g − weather-OK sessions of goal g)."""
    if isinstance(target, Constraints):
        G = target.group_rules()
    else:
        G = {None: GroupRule(target)}
    groups_of = groups_of or {}
    out = []
    for w in range(risk.members):
        loss = 0
        for gk, g in G.items():
            ok = sum(risk.feasible.get(k, [0] * risk.members)[w] for k in selected if groups_of.get(k) == gk)
            loss += max(0, g.target - ok)
        out.append(loss)
    return out


def cvar_of(losses: list[float], probs: list[float], alpha: float) -> tuple[float, float]:
    """(η*, CVaR) for a discrete distribution; η* is one of the loss values."""
    best = (math.inf, 0.0)
    for eta in sorted(set(losses)):
        value = eta + sum(p * max(L - eta, 0) for L, p in zip(losses, probs)) / (1 - alpha)
        if value < best[0] - 1e-12:
            best = (value, eta)
    return best[1], best[0]


def gains(pool: list[OptCandidate], risk: ScenarioModel | None, bonus: dict[int, float] | None, expected: bool) -> dict[int, float]:
    bonus = bonus or {}
    out = {}
    for c in pool:
        base = c.score
        if expected and risk is not None and risk.utilities and c.key in risk.utilities:
            base = sum(p * u for p, u in zip(risk.probs(), risk.utilities[c.key]))
        out[c.key] = base + bonus.get(c.key, 0.0)
    return out


def evaluate(selected: list[int], pool: list[OptCandidate], rules: Constraints, risk: ScenarioModel | None = None,
             bonus: dict[int, float] | None = None, expected: bool = False) -> dict[str, Any]:
    """Exact (unscaled) metrics of a schedule, used by every solver and baseline alike."""
    g = gains(pool, risk, bonus, expected)
    util = sum(g[k] for k in selected)
    groups_of = {c.key: c.group for c in pool}
    G = rules.group_rules()
    per = {gk: sum(1 for k in selected if groups_of.get(k) == gk) for gk in G}
    shortfall = sum(max(G[gk].target - n, 0) for gk, n in per.items())
    out: dict[str, Any] = {"scheduled": len(selected), "shortfall": shortfall, "utility": round(util, 6),
                           "weighted_shortfall": sum(G[gk].weight * max(G[gk].target - n, 0) for gk, n in per.items())}
    if len(G) > 1 or None not in G:
        out["per_goal"] = {str(gk): {"scheduled": n, "target": G[gk].target, "shortfall": max(G[gk].target - n, 0)} for gk, n in per.items()}
    if risk is not None:
        L = scenario_losses(selected, risk, rules, groups_of)
        eta, cv = cvar_of(L, risk.probs(), risk.alpha)
        ok = [sum(risk.feasible.get(k, [0] * risk.members)[w] for k in selected) for w in range(risk.members)]
        out["worst_case_loss"] = max(L) if L else 0
        out.update({"expected_scenario_shortfall": round(sum(p * x for p, x in zip(risk.probs(), L)), 6),
                    "expected_feasible_sessions": round(sum(p * n for p, n in zip(risk.probs(), ok)), 6),
                    "p_goal_met": round(sum(p for p, x in zip(risk.probs(), L) if x == 0), 6),
                    "cvar": round(cv, 6), "eta": eta})
    return out


def objective_value(selected: list[OptCandidate], target: int) -> float:
    """Legacy single-objective value (utility − 1.001·shortfall), kept for the penalty baseline."""
    total = sum(round(c.score * 1000) for c in selected)
    return (total - SHORTFALL_PENALTY * max(target - len(selected), 0)) / 1000


def lexicographic_key(selected: list[OptCandidate], target: int | Constraints) -> tuple[int, float]:
    """Goal-first ordering: smaller (priority-weighted) shortfall first, then higher total utility."""
    G = target.group_rules() if isinstance(target, Constraints) else {None: GroupRule(target)}
    ws = sum(g.weight * max(g.target - sum(1 for c in selected if c.group == gk), 0) for gk, g in G.items())
    return (-ws, round(sum(c.score for c in selected), 9))


# ── Greedy baseline ────────────────────────────────────────────────────────


def greedy(cands: list[OptCandidate], rules: Constraints, bonus: dict[int, float] | None = None) -> OptimizationResult:
    t0 = time.perf_counter()
    validate_inputs(cands, rules, bonus=bonus)
    conflicts = lock_conflicts(cands, rules)
    if conflicts:
        return OptimizationResult("greedy", "LOCK_CONFLICT", [], None, None, (time.perf_counter() - t0) * 1000,
                                  rules.total_target, rules.total_target, [c["message"] for c in conflicts], lock_conflicts=conflicts)
    g = gains(cands, None, bonus, False)
    G = rules.group_rules()
    chosen: list[OptCandidate] = [c for c in cands if c.forced]
    for c in sorted((c for c in cands if not c.forced and c.eligible), key=lambda c: (-G[c.group].weight, -g[c.key], c.start_epoch)):
        if sum(1 for x in chosen if x.group == c.group) >= G[c.group].target:
            continue
        trial = chosen + [c]
        if not [v for v in validate_schedule(trial, rules) if v["severity"] == "error" and v["code"] != "too_many"]:
            chosen.append(c)
    chosen.sort(key=lambda c: c.start_epoch)
    keys = [c.key for c in chosen]
    ev = evaluate(keys, cands, rules, None, bonus)
    return OptimizationResult(
        solver="greedy", status="FEASIBLE", selected=keys, objective=objective_value(chosen, rules.total_target), best_bound=None,
        runtime_ms=(time.perf_counter() - t0) * 1000, target=rules.total_target, shortfall=ev["shortfall"], utility=ev["utility"],
        mode="greedy", violations=validate_schedule(chosen, rules, pool=cands),
    )


# ── CP-SAT ─────────────────────────────────────────────────────────────────


def _status(solver: cp_model.CpSolver, status: int) -> str:
    return solver.status_name(status)


def solve(
    cands: list[OptCandidate], rules: Constraints, time_limit_seconds: float = 5.0, workers: int = 4,
    risk: ScenarioModel | None = None, bonus: dict[int, float] | None = None, *,
    mode: str = "goal_first", shortfall_weight: float = 1.0, expected_utility: bool = False,
    allow_lock_repair: bool = False, calendar_busy: list[tuple[int, int]] | None = None,
) -> OptimizationResult:
    """See the module docstring. `mode`: goal_first | tradeoff | penalty (legacy baseline)."""
    t0 = time.perf_counter()
    validate_inputs(cands, rules, risk, bonus)
    if mode not in ("goal_first", "tradeoff", "penalty"):
        raise OptimizerInputError(f"unknown mode {mode}")
    reasons: list[str] = []
    dropped: set[int] = set()
    conflicts = lock_conflicts(cands, rules)
    if conflicts:
        if not allow_lock_repair:
            return OptimizationResult("cp-sat", "LOCK_CONFLICT", [], None, None, (time.perf_counter() - t0) * 1000,
                                      rules.total_target, rules.total_target, [c["message"] for c in conflicts], mode=mode,
                                      lock_conflicts=conflicts)
        dropped, info = repair_locks(cands, rules, time_limit_seconds)
        reasons.append(f"Lock repair (authorized) unlocked {sorted(dropped)} to keep the most locks possible ({info['status']}).")
        cands = [OptCandidate(c.key, c.start_epoch, c.end_epoch, c.day, c.score, c.forced and c.key not in dropped,
                              c.busy_start, c.busy_end, c.eligible) for c in cands]
    pool = [c for c in cands if c.eligible or c.forced]
    forced = [c for c in pool if c.forced]
    for c in forced:
        if not c.eligible:
            reasons.append(f"Locked window {c.key} breaks a hard weather or daylight limit; it is kept until you decide.")
    if not pool:
        return OptimizationResult("cp-sat", "NO_CANDIDATES", [], 0.0, None, (time.perf_counter() - t0) * 1000,
                                  rules.total_target, rules.total_target, reasons, sorted(dropped), mode=mode, utility=0.0,
                                  lock_conflicts=conflicts)

    origin = min(c.busy[0] for c in pool)
    m = cp_model.CpModel()
    x = {c.key: m.new_bool_var(f"x{c.key}") for c in pool}
    G = rules.group_rules()
    busy_iv = []
    rec_iv: dict[Any, list] = defaultdict(list)
    for c in pool:
        b0, b1 = c.busy
        busy_iv.append(m.new_optional_fixed_size_interval_var(b0 - origin, b1 - b0, x[c.key], f"b{c.key}"))
        size = c.end_epoch - c.start_epoch + G[c.group].recovery_minutes * 60
        rec_iv[c.group].append(m.new_optional_fixed_size_interval_var(c.start_epoch - origin, size, x[c.key], f"r{c.key}"))
        if c.forced:
            m.add(x[c.key] == 1)
        if (rules.horizon_start is not None and c.start_epoch < rules.horizon_start and not c.forced) or \
           (rules.horizon_end is not None and c.end_epoch > rules.horizon_end and not c.forced):
            m.add(x[c.key] == 0)
    m.add_no_overlap(busy_iv)  # one person: no overlap across any goals
    for ivs in rec_iv.values():  # recovery only within the same goal/activity
        m.add_no_overlap(ivs)
    for (gk, _day), ks in _per_group_day(pool).items():
        if G[gk].max_per_day is not None:
            m.add(sum(x[k] for k in ks) <= G[gk].max_per_day)
    short_g = {}
    for gk, g in G.items():
        mine = [c for c in pool if c.group == gk]
        cnt = sum(x[c.key] for c in mine)
        m.add(cnt <= max(g.target, sum(1 for c in mine if c.forced)))
        short_g[gk] = m.new_int_var(0, g.target, f"short_{gk}")
        m.add(cnt + short_g[gk] >= g.target)
    count = sum(x.values())
    shortfall = sum(short_g.values())
    weighted_short = sum(G[gk].weight * v for gk, v in short_g.items())
    total_target = rules.total_target

    g = gains(pool, risk, bonus, expected_utility)
    gain = {k: round(v * SCALE) for k, v in g.items()}
    utility_term = sum(gain[c.key] * x[c.key] for c in pool)

    # Scenario CVaR terms (shared by every mode)
    use_cvar = risk is not None and risk.weight > 0 and total_target > 0
    Q, risk_term, eta, L = 1, 0, None, []
    if use_cvar:
        uniform = risk.probabilities is None
        w_int = [1] * risk.members if uniform else [round(p * 10_000) for p in risk.probs()]
        Q = sum(w_int)
        R = round(SCALE * risk.weight)
        cz = round(R / (1 - risk.alpha))
        eta = m.new_int_var(0, total_target, "eta")
        z = []
        for w in range(risk.members):
            parts = []
            for gk, g in G.items():  # per-goal weather shortfall, summed: Σ_g max(0, target_g − OK_g)
                l_wg = m.new_int_var(0, g.target, f"L{w}_{gk}")
                m.add(l_wg >= g.target - sum(risk.feasible.get(c.key, [0] * risk.members)[w] * x[c.key] for c in pool if c.group == gk))
                parts.append(l_wg)
            l_w = m.new_int_var(0, total_target, f"L{w}")
            m.add(l_w == sum(parts))
            z_w = m.new_int_var(0, total_target, f"z{w}")
            m.add(z_w >= l_w - eta)
            z.append(z_w)
            L.append(l_w)
        risk_term = R * Q * eta + cz * sum(wi * zi for wi, zi in zip(w_int, z))

    solver = cp_model.CpSolver()
    solver.parameters.num_workers = workers
    stages: list[dict[str, Any]] = []
    deadline = t0 + time_limit_seconds
    lex_ok: bool | None = None

    def run(stage: str) -> int:
        solver.parameters.max_time_in_seconds = max(deadline - time.perf_counter(), 0.05)
        s0 = time.perf_counter()
        st = solver.solve(m)
        stages.append({"stage": stage, "status": _status(solver, st),
                       "objective": solver.objective_value if st in (cp_model.OPTIMAL, cp_model.FEASIBLE) else None,
                       "best_bound": solver.best_objective_bound if st in (cp_model.OPTIMAL, cp_model.FEASIBLE) else None,
                       "runtime_ms": round((time.perf_counter() - s0) * 1000, 2)})
        return st

    divisor = SCALE * Q
    if mode == "goal_first":
        m.minimize(weighted_short)
        st1 = run("1: maximize sessions (priority-weighted)")
        if st1 not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return _fallback(t0, pool, forced, rules, reasons, dropped, mode, stages, conflicts, calendar_busy,
                             f"Stage 1 returned {_status(solver, st1)}")
        best_short = int(round(solver.objective_value))
        lex_ok = st1 == cp_model.OPTIMAL
        if not lex_ok:
            reasons.append("Stage 1 hit the time limit: the session count is the best found, not proven maximal.")
        m.clear_objective()
        m.add(weighted_short <= best_short)
        for c in pool:
            m.add_hint(x[c.key], solver.value(x[c.key]))
        m.maximize(Q * utility_term - risk_term)
        st = run("2: maximize utility − λ·CVaR at that session count")
        if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return _fallback(t0, pool, forced, rules, reasons, dropped, mode, stages, conflicts, calendar_busy,
                             f"Stage 2 returned {_status(solver, st)}")
        lex_ok = lex_ok and st == cp_model.OPTIMAL
    else:
        w_short = round(SCALE * (LEGACY_PENALTY if mode == "penalty" else shortfall_weight))
        m.maximize(Q * (utility_term - w_short * weighted_short) - risk_term)
        st = run("single objective")
        if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return _fallback(t0, pool, forced, rules, reasons, dropped, mode, stages, conflicts, calendar_busy,
                             f"Solver returned {_status(solver, st)}")

    selected = sorted((c for c in pool if solver.value(x[c.key])), key=lambda c: c.start_epoch)
    keys = [c.key for c in selected]
    ev = evaluate(keys, pool, rules, risk, bonus, expected_utility)
    objective = solver.objective_value / divisor
    bound = solver.best_objective_bound / divisor
    risk_out = None
    if use_cvar:
        e = int(solver.value(eta))
        losses = [int(solver.value(v)) for v in L]
        risk_out = {"alpha": risk.alpha, "weight": risk.weight, "members": risk.members, "eta": e,
                    "cvar": ev["cvar"], "expected_shortfall": ev["expected_scenario_shortfall"],
                    "expected_feasible_sessions": ev["expected_feasible_sessions"],
                    "probabilities": "uniform 1/M (assumed: ensemble members are exchangeable)" if risk.probabilities is None else "given",
                    "losses": losses}
    elif risk is not None:
        risk_out = {k: ev[k] for k in ("cvar", "expected_scenario_shortfall", "expected_feasible_sessions")} | {"weight": 0.0}
    violations = validate_schedule(selected, rules, pool=pool, calendar_busy=calendar_busy)
    status = _status(solver, st)
    if any(v["severity"] == "error" for v in violations):
        status = "INVALID"
        reasons.append("Independent validation failed: " + "; ".join(v["message"] for v in violations if v["severity"] == "error"))
    name = "cp-sat" + ("-lex" if mode == "goal_first" else "-penalty" if mode == "penalty" else "-tradeoff") + ("-cvar" if use_cvar else "")
    return OptimizationResult(
        solver=name, status=status, selected=keys, objective=objective, best_bound=bound,
        gap=(abs(bound - objective) / max(abs(objective), 1e-9)) if status in ("OPTIMAL", "FEASIBLE") else None,
        runtime_ms=(time.perf_counter() - t0) * 1000, target=rules.total_target, shortfall=ev["shortfall"], reasons=reasons,
        dropped_locked=sorted(dropped), risk=risk_out, mode=mode, lexicographic_optimal=lex_ok if mode == "goal_first" else None,
        stages=stages, lock_conflicts=conflicts, violations=violations, utility=ev["utility"],
    )


def _fallback(t0, pool, forced, rules, reasons, dropped, mode, stages, conflicts, calendar_busy, why) -> OptimizationResult:
    """No solution within the limit: return the locked sessions only, validated like any result."""
    sel = sorted(forced, key=lambda c: c.start_epoch)
    reasons.append(f"{why}; keeping locked sessions only.")
    violations = validate_schedule(sel, rules, pool=pool, calendar_busy=calendar_busy)
    return OptimizationResult("cp-sat", "FALLBACK", [c.key for c in sel], None, None, (time.perf_counter() - t0) * 1000,
                              rules.total_target, evaluate([c.key for c in sel], pool, rules)['shortfall'], reasons, sorted(dropped), mode=mode,
                              lexicographic_optimal=False if mode == "goal_first" else None, stages=stages,
                              lock_conflicts=conflicts, violations=violations,
                              utility=round(sum(c.score for c in sel), 6))


def select_sessions(candidates: list[OptCandidate], target: int, separate_days: bool, min_gap_minutes: int = 0,
                    time_limit_seconds: float = 5.0) -> list[int]:
    """Backward-compatible wrapper used by older call sites."""
    rules = Constraints(target, 1 if separate_days else None, min_gap_minutes)
    return solve(candidates, rules, time_limit_seconds).selected
