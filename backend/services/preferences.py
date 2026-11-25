"""Phase 4 personalization: Bayesian pairwise preferences + Linear Thompson Sampling.

Preference features φ(c) ∈ [0, 1]⁸ (schema 1): the four Layer-A weather component scores
(temperature comfort, low precipitation, calm wind, daylight margin) and one-hot start-time
buckets (morning, midday, afternoon, evening). One parameter vector θ per user and activity,
plus a reward bias b used only by the absolute-reward likelihood.

Model (documented assumptions)
    utility(c)        = offset + θ·φ(c) / K                     K = SCALE = 6
    P(A ≻ B)          = σ(θ·(φ_A − φ_B))                         Bradley–Terry
    reward r for c    ~ N(offset + b + θ·φ(c)/K, s_k²)            Linear Thompson Sampling
                      s_k = 0.5 for accepted / added (weak), 0.25 otherwise
    prior             θ ~ N(μ₀, PRIOR_SD² I),  b ~ N(0, BIAS_SD²)

μ₀ is built from the user's manual soft preferences and the activity profile so that, with no
feedback, utility(c) equals the Layer-A utility exactly (`offset` is Layer A's constant
time-of-day floor). Inference: MAP by damped Newton (the negative log posterior is strictly
convex), Laplace approximation Σ = H⁻¹ at the MAP.

Feedback (raw outcomes are stored first in `interaction_events`; rewards are derived by the
versioned reward function and stored in `reward_events`):
    completed 1.0 · accepted / added 0.6 · rejected (removed) 0.2 · weather_cancelled 0.0
    rated: rating / 4 · moved: a revealed pairwise preference (new ≻ old, weight 0.5)
    calendar_cancelled, not_completed, viewed and *missing* feedback: no reward.
Only the latest reward per window is used, so "accepted" followed by "completed" counts once.

Exploration: one θ̃ ~ N(μ, (λΣ)) per plan (λ = BANDIT_EXPLORATION, seeded and logged). Only
eligible windows (all hard limits passed) are scored at all, and only windows whose posterior
mean is within BANDIT_SAFE_MARGIN of the best use the sampled value; the rest use the mean,
so exploration never promotes a poor or unsafe window.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import (
    InteractionEvent,
    Location,
    Plan,
    Preference,
    PreferenceComparison,
    PreferencePosterior,
    RecommendationImpression,
    RewardEvent,
)
from ..schemas import PreferredConditions
from .candidates import TIME_BUCKETS
from .utility import LABELS, TENTATIVE_CONFIDENCE, utility, weights_for

FEATURE_SCHEMA = 1
WEATHER = ["temperature", "precipitation", "wind", "daylight"]
BUCKETS = ["morning", "midday", "afternoon", "evening"]
PREF_FEATURES = WEATHER + BUCKETS
FEATURE_LABELS = {**{k: LABELS[k] for k in WEATHER}, **{b: f"Starting in the {b}" for b in BUCKETS}}
D = len(PREF_FEATURES)

SCALE = 6.0
PRIOR_SD = 2.0
BIAS_SD = 3.0
REWARD_SD = 0.25
# Acceptance is a weak signal (people accept whole plans), so it gets a wider noise model.
REWARD_SD_BY_KIND = {"accepted": 0.5, "added": 0.5}
REWARD_FUNCTION = "v1"
REWARDS = {"completed": 1.0, "accepted": 0.6, "added": 0.6, "rejected": 0.2, "weather_cancelled": 0.0}
SOURCE_WEIGHT = {"calibration": 1.0, "session_move": 0.5}
INTERACTION_KINDS = (
    "accepted", "added", "rejected", "moved", "completed", "not_completed",
    "weather_cancelled", "calendar_cancelled", "rated", "viewed",
)
EIG_STOP = 0.01  # nats: below this a further question is not worth asking
POSTERIOR_SAMPLES = 256


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 0.5 * (1 + np.tanh(0.5 * z))


# ── Features and prior ──────────────────────────────────────────────────────


def phi(features: dict[str, float]) -> list[float]:
    comps = {c.name: c.score for c in utility(features, PreferredConditions()).components}
    minute = round(float(features.get("start_hour_local", 0.0)) * 60)
    buckets = [1.0 if TIME_BUCKETS[b][0] <= minute < TIME_BUCKETS[b][1] else 0.0 for b in BUCKETS]
    return [round(comps[n], 6) for n in WEATHER] + buckets


def confidence(features: dict[str, float]) -> float:
    return 1.0 if features.get("forecast_available", 1.0) else TENTATIVE_CONFIDENCE


@dataclass
class Prior:
    mean: np.ndarray  # θ prior mean (D,)
    offset: float  # Layer-A constant not captured by φ

    @property
    def full_mean(self) -> np.ndarray:
        return np.append(self.mean, 0.0)

    @property
    def precision(self) -> np.ndarray:
        return np.diag([1 / PRIOR_SD**2] * D + [1 / BIAS_SD**2])


def prior_for(preferred: PreferredConditions, activity: str) -> Prior:
    w = weights_for(preferred, activity)
    total = sum(w.values()) or 1.0
    weather = [SCALE * w[n] / total for n in WEATHER]
    times = [SCALE * 0.75 * w["time_of_day"] / total if b in preferred.preferred_times else 0.0 for b in BUCKETS]
    return Prior(np.array(weather + times), 0.25 * w["time_of_day"] / total)


# ── Inference ───────────────────────────────────────────────────────────────


@dataclass
class Observations:
    diffs: list[list[float]] = field(default_factory=list)  # φ_winner − φ_loser
    weights: list[float] = field(default_factory=list)
    phis: list[list[float]] = field(default_factory=list)
    rewards: list[float] = field(default_factory=list)
    reward_sd: list[float] = field(default_factory=list)  # per reward; REWARD_SD when missing

    @property
    def count(self) -> int:
        return len(self.diffs) + len(self.rewards)


@dataclass
class Posterior:
    mean: np.ndarray  # (D+1,) last entry = reward bias
    cov: np.ndarray  # (D+1, D+1)
    iterations: int
    n_comparisons: int
    n_rewards: int

    @property
    def theta(self) -> np.ndarray:
        return self.mean[:D]

    @property
    def theta_cov(self) -> np.ndarray:
        return self.cov[:D, :D]


def fit(prior: Prior, obs: Observations, max_iter: int = 100, tol: float = 1e-10) -> Posterior:
    """MAP of the log posterior by damped Newton; Laplace covariance at the optimum."""
    mu0, lam0 = prior.full_mean, prior.precision
    Dm = np.array(obs.diffs, dtype=float).reshape(-1, D)
    Dm = np.hstack([Dm, np.zeros((len(Dm), 1))])  # the bias cancels in a comparison
    w = np.array(obs.weights, dtype=float)
    X = np.array(obs.phis, dtype=float).reshape(-1, D)
    X = np.hstack([X, np.ones((len(X), 1))])
    t = SCALE * (np.array(obs.rewards, dtype=float) - prior.offset)
    sds = np.array(obs.reward_sd + [REWARD_SD] * (len(obs.rewards) - len(obs.reward_sd)), dtype=float)
    s2 = (SCALE * sds) ** 2

    def loss(th: np.ndarray) -> float:
        dv = th - mu0
        return float(0.5 * dv @ lam0 @ dv + np.sum(w * np.logaddexp(0, -(Dm @ th))) + np.sum((X @ th - t) ** 2 / (2 * s2)))

    def grad_hess(th: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        p = _sigmoid(Dm @ th)
        g = lam0 @ (th - mu0) - Dm.T @ (w * (1 - p)) + X.T @ ((X @ th - t) / s2)
        H = lam0 + (Dm.T * (w * p * (1 - p))) @ Dm + (X.T / s2) @ X
        return g, H

    th = mu0.copy()
    it = 0
    for it in range(1, max_iter + 1):
        g, H = grad_hess(th)
        step = np.linalg.solve(H, g)
        f0, a = loss(th), 1.0
        while a > 1e-8 and loss(th - a * step) > f0 - 1e-4 * a * float(g @ step):
            a /= 2
        th = th - a * step
        if np.max(np.abs(a * step)) < tol:
            break
    _, H = grad_hess(th)
    cov = np.linalg.inv(H)
    return Posterior(th, (cov + cov.T) / 2, it, len(obs.diffs), len(obs.rewards))


def prob_prefers(post: Posterior, phi_a: list[float], phi_b: list[float]) -> float:
    """Predictive P(A ≻ B) with the probit approximation of the logistic-Gaussian integral."""
    d = np.asarray(phi_a) - np.asarray(phi_b)
    var = float(d @ post.theta_cov @ d)
    return float(_sigmoid(np.array(post.theta @ d / math.sqrt(1 + math.pi * var / 8))))


def predict(prior: Prior, post: Posterior, features: list[dict[str, float]]) -> tuple[np.ndarray, np.ndarray]:
    """(mean utility, sd) per window, on the Layer-A scale with the tentative confidence factor."""
    if not features:
        return np.zeros(0), np.zeros(0)
    P = np.array([phi(f) for f in features])
    conf = np.array([confidence(f) for f in features])
    mean = np.clip(prior.offset + P @ post.theta / SCALE, 0, 1) * conf
    sd = np.sqrt(np.einsum("ij,jk,ik->i", P, post.theta_cov, P)) / SCALE * conf
    return mean, sd


# ── Persistence of observations ─────────────────────────────────────────────


def observations(db: Session, user_id: int, activity: str) -> Observations:
    obs = Observations()
    for c in db.scalars(select(PreferenceComparison).where(
        PreferenceComparison.user_id == user_id, PreferenceComparison.activity == activity,
        PreferenceComparison.choice.in_(("a", "b")), PreferenceComparison.feature_schema == FEATURE_SCHEMA,
    ).order_by(PreferenceComparison.id)):
        win, lose = (c.phi_a, c.phi_b) if c.choice == "a" else (c.phi_b, c.phi_a)
        obs.diffs.append([x - y for x, y in zip(win, lose)])
        obs.weights.append(SOURCE_WEIGHT.get(c.source, 1.0))
    latest: dict[int, tuple[RewardEvent, str]] = {}
    for r, kind in db.execute(select(RewardEvent, InteractionEvent.kind).join(
        InteractionEvent, InteractionEvent.id == RewardEvent.interaction_id).where(
        RewardEvent.user_id == user_id, RewardEvent.activity == activity, RewardEvent.feature_schema == FEATURE_SCHEMA,
    ).order_by(RewardEvent.id)):
        latest[r.candidate_id] = (r, kind)
    for r, kind in latest.values():
        obs.phis.append(list(r.phi))
        obs.rewards.append(r.reward)
        obs.reward_sd.append(REWARD_SD_BY_KIND.get(kind, REWARD_SD))
    return obs


def preferred_for(db: Session, user_id: int, location_id: int | None) -> PreferredConditions:
    q = select(Preference).where(Preference.user_id == user_id)
    if location_id is not None:
        q = q.where(Preference.location_id == location_id)
    row = db.scalar(q.order_by(Preference.id.desc()).limit(1))
    return PreferredConditions(**row.preferred) if row else PreferredConditions()


def current(db: Session, user_id: int, activity: str, preferred: PreferredConditions) -> tuple[Prior, Posterior, Observations]:
    prior = prior_for(preferred, activity)
    obs = observations(db, user_id, activity)
    return prior, fit(prior, obs), obs


def snapshot(db: Session, user_id: int, activity: str, preferred: PreferredConditions) -> PreferencePosterior:
    prior, post, _ = current(db, user_id, activity, preferred)
    row = PreferencePosterior(
        user_id=user_id, activity=activity, feature_names=PREF_FEATURES, feature_schema=FEATURE_SCHEMA,
        prior_mean=[round(float(x), 6) for x in prior.mean], prior_sd=PRIOR_SD,
        mean=[float(x) for x in post.mean], cov=[[float(x) for x in r] for r in post.cov],
        n_comparisons=post.n_comparisons, n_rewards=post.n_rewards, iterations=post.iterations,
    )
    db.add(row)
    return row


def reward_for(kind: str, details: dict[str, Any]) -> float | None:
    if kind == "rated" and details.get("rating") is not None:
        return max(0.0, min(4.0, float(details["rating"]))) / 4
    return REWARDS.get(kind)


def record_interaction(
    db: Session, plan: Plan, kind: str, *, session_id: int | None = None, candidate: Any = None,
    details: dict[str, Any] | None = None, source: str = "user", moved_from: Any = None,
) -> InteractionEvent:
    """Store the raw outcome, then derive its reward / revealed comparison (if any)."""
    if kind not in INTERACTION_KINDS:
        raise ValueError(f"unknown interaction kind {kind}")
    details = dict(details or {})
    if moved_from is not None:
        details["from_candidate_id"] = moved_from.id
    from .planner import goal_for

    activity = goal_for(plan, candidate).activity if candidate is not None else plan.goal.activity
    event = InteractionEvent(
        user_id=plan.user_id, kind=kind, activity=activity, plan_id=plan.id, session_id=session_id,
        candidate_id=candidate.id if candidate is not None else None, details=details, source=source,
    )
    db.add(event)
    db.flush()
    if not get_settings().online_learning_enabled or candidate is None:
        return event
    changed = False
    r = reward_for(kind, details)
    if r is not None:
        db.add(RewardEvent(
            user_id=plan.user_id, interaction_id=event.id, activity=activity, candidate_id=candidate.id,
            reward=r, reward_function=REWARD_FUNCTION, phi=phi(candidate.features), feature_schema=FEATURE_SCHEMA,
        ))
        changed = True
    if kind == "moved" and moved_from is not None:
        tz = ZoneInfo(plan.location.timezone)
        db.add(PreferenceComparison(
            user_id=plan.user_id, activity=activity, source="session_move", location_id=plan.location_id,
            start_a=candidate.start_epoch, start_b=moved_from.start_epoch,
            phi_a=phi(candidate.features), phi_b=phi(moved_from.features),
            display_a=window_display(candidate.start_epoch, candidate.end_epoch, candidate.features, candidate.display, tz),
            display_b=window_display(moved_from.start_epoch, moved_from.end_epoch, moved_from.features, moved_from.display, tz),
            feature_schema=FEATURE_SCHEMA, selection={"interaction_id": event.id}, choice="a",
            answered_at=datetime.now(timezone.utc),
        ))
        changed = True
    if changed:
        db.flush()
        snapshot(db, plan.user_id, activity, preferred_for(db, plan.user_id, plan.location_id))
    return event


# ── Ranker used by the planner ──────────────────────────────────────────────


class BayesianRanker:
    """Shared ranker interface. Posterior mean utility, or a Thompson sample when exploring."""

    name = "bayes-pairwise-ts"
    model_version_id: int | None = None

    def __init__(self, prior: Prior, post: Posterior, exploration: float = 0.0, safe_margin: float = 0.15, seed: int | None = None):
        self.prior, self.post = prior, post
        self.exploration, self.safe_margin, self.seed = exploration, safe_margin, seed
        self._theta_sample: np.ndarray | None = None
        if exploration > 0:
            rng = np.random.default_rng(seed)
            L = np.linalg.cholesky(post.theta_cov + 1e-12 * np.eye(D))
            self._theta_sample = post.theta + exploration * L @ rng.standard_normal(D)

    def details(self, features: list[dict[str, float]]) -> list[dict[str, Any]]:
        mean, sd = predict(self.prior, self.post, features)
        if not len(mean):
            return []
        best = float(mean.max())
        out = []
        for i, f in enumerate(features):
            p = np.asarray(phi(f))
            contrib = self.post.theta * p / SCALE * confidence(f)
            sampled = None
            explored = False
            score = float(mean[i])
            if self._theta_sample is not None:
                sampled = float(np.clip(self.prior.offset + p @ self._theta_sample / SCALE, 0, 1) * confidence(f))
                if mean[i] >= best - self.safe_margin:
                    score, explored = sampled, True
            out.append({
                "model": self.name, "mean": round(float(mean[i]), 4), "sd": round(float(sd[i]), 4),
                "sampled": None if sampled is None else round(sampled, 4), "explored": explored,
                "score": score, "offset": round(self.prior.offset * confidence(f), 4),
                "contributions": [{"name": n, "label": FEATURE_LABELS[n], "value": round(float(p[j]), 4),
                                   "weight": round(float(self.post.theta[j] / SCALE), 4),
                                   "contribution": round(float(contrib[j]), 4)} for j, n in enumerate(PREF_FEATURES) if p[j]],
            })
        return out

    def score(self, features: list[dict[str, float]], preferred: PreferredConditions | None = None) -> list[float]:
        return [d["score"] for d in self.details(features)]


def plan_seed(db: Session, user_id: int) -> int:
    s = get_settings()
    if s.bandit_seed is not None:
        return s.bandit_seed
    n = db.scalar(select(func.count()).select_from(Plan).where(Plan.user_id == user_id)) or 0
    return (user_id * 1_000_003 + n) % (2**31 - 1)


def learned_ranker(db: Session, user_id: int, activity: str, preferred: PreferredConditions, *, explore: bool, seed: int | None) -> BayesianRanker | None:
    s = get_settings()
    if s.ranking_model == "utility":
        return None
    prior, post, obs = current(db, user_id, activity, preferred)
    if obs.count < s.personalization_min_observations:
        return None
    return BayesianRanker(prior, post, s.bandit_exploration if explore else 0.0, s.bandit_safe_margin, seed)


# ── Impressions ─────────────────────────────────────────────────────────────


def log_impressions(db: Session, plan: Plan, seed: int | None = None, exploration: float | None = None) -> int:
    """Record every window the API serves for display (sessions and their alternatives), once."""
    seen = {(cid, role) for cid, role in db.execute(
        select(RecommendationImpression.candidate_id, RecommendationImpression.role).where(RecommendationImpression.plan_id == plan.id))}
    by_id = {c.id: c for c in plan.candidates}
    rows = []
    sessions = sorted(plan.sessions, key=lambda s: s.candidate.start_epoch)
    served = [(s.candidate, "session", i) for i, s in enumerate(sessions)]
    pos = 0
    for s in sessions:
        for cid in s.alternative_ids or []:
            if cid in by_id:
                served.append((by_id[cid], "alternative", pos))
                pos += 1
    for c, role, position in served:
        if (c.id, role) in seen:
            continue
        seen.add((c.id, role))
        pref = (c.display or {}).get("preference") or {}
        rows.append(RecommendationImpression(
            user_id=plan.user_id, plan_id=plan.id, candidate_id=c.id, role=role, position=position, rank=c.rank,
            policy=plan.ranker_name or "utility-v1",
            mean_utility=pref.get("mean", c.score), sd_utility=pref.get("sd"), sampled_utility=pref.get("sampled"),
            explored=bool(pref.get("explored")), seed=seed, exploration=exploration,
        ))
    db.add_all(rows)
    return len(rows)


# ── Active calibration ──────────────────────────────────────────────────────


def window_display(start: int, end: int, features: dict[str, float], display: dict[str, Any], tz: ZoneInfo) -> dict[str, Any]:
    return {
        "start": datetime.fromtimestamp(start, tz).isoformat(),
        "end": datetime.fromtimestamp(end, tz).isoformat(),
        "tentative": bool(display.get("provisional")),
        "condition_text": display.get("condition_text"),
        "condition_icon": display.get("condition_icon"),
        "temp_c": features.get("temp_mean_c"),
        "feelslike_c": features.get("feelslike_mean_c"),
        "chance_of_rain": features.get("rain_chance_max"),
        "chance_of_snow": features.get("snow_chance_max"),
        "wind_kph": features.get("wind_kph_max"),
    }


def eig(post: Posterior, diffs: np.ndarray, rng: np.random.Generator, samples: int = POSTERIOR_SAMPLES) -> np.ndarray:
    """Expected information gain about θ from asking each pair (BALD): H[E p] − E[H p]."""
    L = np.linalg.cholesky(post.theta_cov + 1e-12 * np.eye(D))
    thetas = post.theta + (L @ rng.standard_normal((D, samples))).T  # (S, D)
    p = np.clip(_sigmoid(diffs @ thetas.T), 1e-12, 1 - 1e-12)  # (P, S)

    def h(q):
        return -(q * np.log(q) + (1 - q) * np.log(1 - q))

    return h(p.mean(axis=1)) - h(p).mean(axis=1)


@dataclass
class Window:
    start: int
    end: int
    features: dict[str, float]
    display: dict[str, Any]


def choose_pair(post: Posterior, windows: list[Any], asked: list[Any], seed: int, phis: list[list[float]] | None = None) -> dict[str, Any] | None:
    """Most informative non-redundant pair, preferring pairs that differ mainly in one dimension.

    `windows` need `.start`; `asked` items need `.start_a`, `.start_b`, `.phi_a`, `.phi_b`.
    `phis` overrides φ(window.features) (used by the simulator).
    """
    rng = np.random.default_rng(seed)
    if phis is None:
        phis = [phi(w.features) for w in windows]
    if len(windows) > 60:  # keep the pair count small: spread over the ranked list
        idx = sorted(set(np.linspace(0, len(windows) - 1, 60).round().astype(int)))
        windows, phis = [windows[i] for i in idx], [phis[i] for i in idx]
    if len(windows) < 2:
        return None
    P = np.array(phis, dtype=float)
    i, j = np.triu_indices(len(windows), k=1)
    diffs = P[i] - P[j]
    norms = np.linalg.norm(diffs, axis=1)
    keep = norms >= 0.1
    asked_pairs = {frozenset((c.start_a, c.start_b)) for c in asked}
    prev = np.array([np.asarray(c.phi_a) - np.asarray(c.phi_b) for c in asked]).reshape(-1, D)
    prev_n = np.linalg.norm(prev, axis=1)
    if len(prev):
        cos = np.abs(diffs @ prev.T) / np.maximum(norms[:, None] * prev_n[None, :], 1e-12)
        keep &= ~(cos > 0.95).any(axis=1)
    for k in np.flatnonzero(keep):
        if frozenset((windows[i[k]].start, windows[j[k]].start)) in asked_pairs:
            keep[k] = False
    if not keep.any():
        return None
    ks = np.flatnonzero(keep)
    gains = eig(post, diffs[ks], rng)
    isolation = np.abs(diffs[ks]).max(axis=1) / np.abs(diffs[ks]).sum(axis=1)
    score = gains * (0.75 + 0.25 * isolation)
    best = int(np.argmax(score))
    k = ks[best]
    ia, ib = int(i[k]), int(j[k])
    if rng.random() < 0.5:  # random side to avoid position bias
        ia, ib = ib, ia
    a, b = windows[ia], windows[ib]
    d = P[ia] - P[ib]
    focus = PREF_FEATURES[int(np.argmax(np.abs(d)))]
    return {"a": a, "b": b, "index_a": ia, "index_b": ib, "eig": float(gains[best]), "isolation": float(isolation[best]),
            "focus": "time_of_day" if focus in BUCKETS else focus, "pool": len(windows)}


def comparison_out(c: PreferenceComparison) -> dict[str, Any]:
    return {
        "id": c.id, "source": c.source, "activity": c.activity, "choice": c.choice,
        "a": c.display_a, "b": c.display_b,
        "focus": (c.selection or {}).get("focus"),
        "focus_label": LABELS.get((c.selection or {}).get("focus") or "", None),
        "expected_information_gain": (c.selection or {}).get("eig"),
        "predicted_p_a": (c.selection or {}).get("p_a"),
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def calibration_progress(db: Session, user_id: int, activity: str) -> dict[str, int]:
    rows = db.execute(select(PreferenceComparison.choice, func.count()).where(
        PreferenceComparison.user_id == user_id, PreferenceComparison.activity == activity,
        PreferenceComparison.source == "calibration").group_by(PreferenceComparison.choice)).all()
    counts = {k: n for k, n in rows}
    return {"answered": counts.get("a", 0) + counts.get("b", 0), "skipped": counts.get("skip", 0),
            "max": get_settings().calibration_max_comparisons}


def next_comparison(db: Session, user_id: int, location: Location, activity: str, drafts: list[Any], preferred: PreferredConditions) -> dict[str, Any]:
    progress = calibration_progress(db, user_id, activity)
    now = datetime.now(timezone.utc).timestamp()
    pending = db.scalar(select(PreferenceComparison).where(
        PreferenceComparison.user_id == user_id, PreferenceComparison.activity == activity,
        PreferenceComparison.source == "calibration", PreferenceComparison.choice.is_(None),
    ).order_by(PreferenceComparison.id.desc()).limit(1))
    if pending is not None and min(pending.start_a, pending.start_b) > now:
        return {"done": False, "comparison": comparison_out(pending), "progress": progress}
    if progress["answered"] >= progress["max"]:
        return {"done": True, "reason": f"You've answered {progress['answered']} questions, the most we ask.", "progress": progress}
    prior, post, _ = current(db, user_id, activity, preferred)
    tz = ZoneInfo(location.timezone)
    windows = [Window(d.start_epoch, d.end_epoch, d.features, d.display) for d in drafts
               if d.eligible and not d.display.get("provisional") and d.start_epoch > now]
    mean, _ = predict(prior, post, [w.features for w in windows])
    windows = [w for _, w in sorted(zip(-mean, windows), key=lambda x: (x[0], x[1].start))]
    asked = list(db.scalars(select(PreferenceComparison).where(
        PreferenceComparison.user_id == user_id, PreferenceComparison.activity == activity)))
    pick = choose_pair(post, windows, asked, seed=user_id * 7919 + len(asked))
    if pick is None:
        return {"done": True, "reason": "There aren't enough different forecast windows to compare right now. Try again after the forecast changes.", "progress": progress}
    if pick["eig"] < EIG_STOP:
        return {"done": True, "reason": "Your answers already settle how you'd choose between the windows in this forecast.", "progress": progress}
    a, b = pick["a"], pick["b"]
    row = PreferenceComparison(
        user_id=user_id, activity=activity, source="calibration", location_id=location.id,
        start_a=a.start, start_b=b.start, phi_a=phi(a.features), phi_b=phi(b.features),
        display_a=window_display(a.start, a.end, a.features, a.display, tz),
        display_b=window_display(b.start, b.end, b.features, b.display, tz),
        feature_schema=FEATURE_SCHEMA,
        selection={"eig": round(pick["eig"], 5), "isolation": round(pick["isolation"], 4), "focus": pick["focus"],
                   "pool": pick["pool"], "p_a": round(prob_prefers(post, phi(a.features), phi(b.features)), 4),
                   "method": "BALD over Laplace posterior samples"},
    )
    db.add(row)
    db.commit()
    return {"done": False, "comparison": comparison_out(row), "progress": progress}


def answer(db: Session, user_id: int, comparison_id: int, choice: str) -> PreferenceComparison:
    row = db.get(PreferenceComparison, comparison_id)
    if row is None or row.user_id != user_id:
        raise LookupError("Comparison not found")
    if row.choice is not None:
        raise ValueError(f"Already answered ({row.choice})")
    row.choice = choice
    row.answered_at = datetime.now(timezone.utc)
    db.flush()
    if choice in ("a", "b"):
        snapshot(db, user_id, row.activity, preferred_for(db, user_id, row.location_id))
    db.commit()
    return row


def learned_summary(db: Session, user_id: int, activity: str, preferred: PreferredConditions) -> dict[str, Any]:
    s = get_settings()
    prior, post, obs = current(db, user_id, activity, preferred)
    sd = np.sqrt(np.diag(post.theta_cov))
    features = []
    for j, n in enumerate(PREF_FEATURES):
        m, p0 = post.theta[j] / SCALE, prior.mean[j] / SCALE
        features.append({
            "name": n, "label": FEATURE_LABELS[n], "group": "weather" if n in WEATHER else "time",
            "prior_weight": round(float(p0), 4), "weight": round(float(m), 4), "sd": round(float(sd[j] / SCALE), 4),
            "ci95": [round(float(m - 1.96 * sd[j] / SCALE), 4), round(float(m + 1.96 * sd[j] / SCALE), 4)],
            "change": round(float(m - p0), 4),
            "prior_sd": round(PRIOR_SD / SCALE, 4),
        })
    interactions = dict(db.execute(select(InteractionEvent.kind, func.count()).where(
        InteractionEvent.user_id == user_id, InteractionEvent.activity == activity).group_by(InteractionEvent.kind)).all())
    impressions = db.scalar(select(func.count()).select_from(RecommendationImpression).where(RecommendationImpression.user_id == user_id)) or 0
    active = s.ranking_model != "utility" and obs.count >= s.personalization_min_observations
    return {
        "activity": activity,
        "model": "Bradley–Terry + linear reward, Gaussian prior, MAP + Laplace",
        "feature_schema": FEATURE_SCHEMA,
        "ranker_active": active,
        "ranker": BayesianRanker.name if active else "utility-v1",
        "scale": SCALE,
        "observations": {"comparisons": len(obs.diffs), "rewards": len(obs.rewards), "total": obs.count,
                         "needed": s.personalization_min_observations},
        "calibration": calibration_progress(db, user_id, activity),
        "interactions": interactions,
        "impressions": impressions,
        "reward_bias": round(float(post.mean[D] / SCALE), 4),
        "features": features,
        "exploration": {"scale": s.bandit_exploration, "safe_margin": s.bandit_safe_margin},
        "reward_function": {"version": REWARD_FUNCTION, "rewards": REWARDS, "rated": "rating / 4",
                            "moved": "pairwise: new time ≻ old time (weight 0.5)",
                            "no_reward": ["calendar_cancelled", "not_completed", "viewed", "missing feedback"]},
    }


def reset(db: Session, user_id: int, activity: str) -> None:
    """Forget learned preferences (comparisons, rewards, posteriors). Raw interaction logs stay."""
    for model in (PreferenceComparison, RewardEvent, PreferencePosterior):
        db.execute(delete(model).where(model.user_id == user_id, model.activity == activity))
    db.commit()
