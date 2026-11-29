"""Phase 4: Bayesian pairwise preferences, active comparisons, Thompson sampling, feedback logging."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import select

from backend.db import SessionLocal
from backend.evaluation import preference_sim as sim
from backend.models import InteractionEvent, PreferenceComparison, RecommendationImpression, RewardEvent
from backend.schemas import PreferredConditions
from backend.services import candidates as cand
from backend.services import preferences as P
from backend.services.utility import utility

from .fixtures import TZ, make_forecast
from .test_api import setup_user


def drafts(preferred: PreferredConditions):
    from zoneinfo import ZoneInfo
    from backend.models import AvailabilityRule

    today = datetime.now(ZoneInfo(TZ)).date()
    rules = [AvailabilityRule(weekday=d, start_local="06:00", end_local="20:00") for d in range(7)]
    from backend.schemas import WeatherLimits

    now = datetime.combine(today, datetime.min.time(), ZoneInfo(TZ)).astimezone(timezone.utc)
    from backend.services.weather import normalize_forecast

    return cand.generate(normalize_forecast(make_forecast(today, 3)), rules, [], 30, WeatherLimits(), preferred, 60, now, 3, 0, 0)


# ── Model ──────────────────────────────────────────────────────────────────


def test_prior_reproduces_layer_a_utility_exactly():
    pref = PreferredConditions(preferred_times=["morning", "evening"], wind_weight=2.0)
    ds = [d for d in drafts(pref) if d.eligible]
    prior = P.prior_for(pref, "cycle")
    post = P.fit(prior, P.Observations())
    mean, sd = P.predict(prior, post, [d.features for d in ds])
    layer_a = np.array([utility(d.features, pref, "cycle").total for d in ds])
    assert np.allclose(mean, layer_a, atol=1e-6)
    assert (sd > 0).all()
    assert np.allclose(post.mean[: P.D], prior.mean)  # no data → MAP = prior mean


def test_map_is_stationary_and_laplace_covariance_shrinks():
    rng = np.random.default_rng(0)
    theta_true = np.array([1, 3, -2, 0.5, 2, -1, 0, 1.0])
    prior = sim.flat_prior()
    obs = P.Observations()
    for _ in range(60):
        d = rng.uniform(-1, 1, P.D)
        win = d if rng.random() < float(P._sigmoid(np.array(theta_true @ d))) else -d
        obs.diffs.append(win.tolist())
        obs.weights.append(1.0)
    post = P.fit(prior, obs)
    # gradient of the negative log posterior is ~0 at the MAP
    Dm, w = np.array(obs.diffs), np.array(obs.weights)
    g = post.theta / P.PRIOR_SD**2 - Dm.T @ (w * (1 - P._sigmoid(Dm @ post.theta)))
    assert np.abs(g).max() < 1e-6
    assert np.all(np.linalg.eigvalsh(post.cov) > 0)
    assert np.all(np.diag(post.theta_cov) < P.PRIOR_SD**2)  # every direction was observed
    assert sim.cosine(post.theta, theta_true) > 0.7


def test_comparisons_move_the_weight_they_test():
    prior = P.prior_for(PreferredConditions(), "run")
    obs = P.Observations()
    calm, windy = [0.5, 0.5, 1.0, 1, 1, 0, 0, 0], [0.5, 0.5, 0.2, 1, 1, 0, 0, 0]
    for _ in range(5):  # user keeps choosing the windy window: they don't mind wind
        obs.diffs.append(list(np.subtract(windy, calm)))
        obs.weights.append(1.0)
    post = P.fit(prior, obs)
    j = P.PREF_FEATURES.index("wind")
    assert post.theta[j] < prior.mean[j]
    assert post.theta_cov[j, j] < P.PRIOR_SD**2
    # unrelated, unobserved weights stay at the prior
    k = P.PREF_FEATURES.index("temperature")
    assert post.theta[k] == pytest.approx(prior.mean[k], abs=1e-6)


def test_reward_bias_absorbs_a_constant_level():
    """Rewards that equal the prior utility plus a constant say nothing new about θ."""
    prior = P.prior_for(PreferredConditions(), "run")
    obs = P.Observations()
    rng = np.random.default_rng(1)
    for _ in range(40):
        x = rng.uniform(0, 1, P.D)
        obs.phis.append(list(x))
        obs.rewards.append(float(prior.offset + prior.mean @ x / P.SCALE + 0.2))
    post = P.fit(prior, obs)
    # the bias prior shrinks b slightly toward 0, so θ moves a little to compensate
    assert np.abs(post.theta - prior.mean).max() < 0.1
    assert post.mean[P.D] / P.SCALE == pytest.approx(0.2, abs=0.03)


# ── Active learning ────────────────────────────────────────────────────────


def test_eig_prefers_uncertain_directions_and_skips_redundant_pairs():
    prior = sim.flat_prior()
    obs = P.Observations(diffs=[[0, 0, 1, 0, 0, 0, 0, 0]] * 15, weights=[1.0] * 15)  # wind already well known
    post = P.fit(prior, obs)
    rng = np.random.default_rng(0)
    known = np.array([[0, 0, 1, 0, 0, 0, 0, 0.0]])
    unknown = np.array([[1, 0, 0, 0, 0, 0, 0, 0.0]])
    assert P.eig(post, unknown, rng)[0] > P.eig(post, known, rng)[0]

    phis = [[0.5] * 4 + [0] * 4, [0.5, 0.5, 1.0, 0.5, 0, 0, 0, 0], [1.0, 0.5, 0.5, 0.5, 0, 0, 0, 0]]
    windows = [SimpleNamespace(start=i) for i in range(3)]
    pick = P.choose_pair(post, windows, [], seed=1, phis=phis)
    assert pick["focus"] == "temperature"  # the wind-only pair is uninformative now
    asked = [SimpleNamespace(start_a=0, start_b=2, phi_a=phis[0], phi_b=phis[2])]
    again = P.choose_pair(post, windows, asked, seed=1, phis=phis)
    assert again is None or {again["index_a"], again["index_b"]} != {0, 2}


def test_active_selection_beats_random_in_seeded_simulation():
    """SIMULATED users. Deterministic: same seed → same numbers."""
    r1 = sim.run_calibration(users=12, questions=8, seed=3)
    r2 = sim.run_calibration(users=12, questions=8, seed=3)
    assert r1 == r2
    acc = r1["pairwise_accuracy_mean"]
    assert acc["active"][0] == acc["random"][0] == 0.5
    assert acc["active"][-1] >= acc["random"][-1]
    assert acc["active"][-1] > 0.65


# ── Thompson sampling ──────────────────────────────────────────────────────


def test_thompson_sampling_is_seeded_and_only_explores_safe_windows():
    pref = PreferredConditions()
    ds = [d for d in drafts(pref) if d.eligible]
    prior = P.prior_for(pref, "run")
    post = P.fit(prior, P.Observations())
    feats = [d.features for d in ds]
    a = P.BayesianRanker(prior, post, 1.0, 0.05, seed=42).details(feats)
    b = P.BayesianRanker(prior, post, 1.0, 0.05, seed=42).details(feats)
    c = P.BayesianRanker(prior, post, 1.0, 0.05, seed=43).details(feats)
    assert a == b and a != c
    best = max(x["mean"] for x in a)
    for x in a:
        if x["mean"] < best - 0.05:
            assert not x["explored"] and x["score"] == pytest.approx(x["mean"], abs=1e-4)
    greedy = P.BayesianRanker(prior, post, 0.0, 0.05, seed=42).details(feats)
    assert all(x["score"] == pytest.approx(x["mean"], abs=1e-4) and x["sampled"] is None for x in greedy)


def test_reward_function():
    assert P.reward_for("completed", {}) == 1.0
    assert P.reward_for("weather_cancelled", {}) == 0.0
    assert P.reward_for("rated", {"rating": 3}) == 0.75
    for kind in ("calendar_cancelled", "not_completed", "viewed", "moved"):
        assert P.reward_for(kind, {}) is None  # never treated as negative


def test_bandit_simulation_is_reproducible_and_learning_beats_static_prior():
    r1 = sim.run_bandit(users=6, rounds=20, seed=5)
    assert r1 == sim.run_bandit(users=6, rounds=20, seed=5)
    regret = r1["cumulative_regret_mean"]
    assert regret["thompson"] < regret["prior_only"] and regret["greedy"] < regret["prior_only"]


# ── API ────────────────────────────────────────────────────────────────────


def test_calibration_flow_updates_posterior_and_activates_learned_ranker(api, user_headers):
    h = user_headers
    loc, goal = setup_user(api, h)
    learned = api.get("/api/preferences/learned", headers=h).json()
    assert learned["ranker_active"] is False and learned["observations"]["total"] == 0

    q = api.get("/api/preferences/calibration", params={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    assert q["done"] is False
    comp = q["comparison"]
    assert comp["a"]["start"] != comp["b"]["start"] and comp["expected_information_gain"] > 0
    # asking again returns the same pending question (idempotent)
    assert api.get("/api/preferences/calibration", headers=h).json()["comparison"]["id"] == comp["id"]

    r = api.post("/api/preferences/comparison", json={"comparison_id": comp["id"], "choice": "skip"}, headers=h).json()
    assert r["learned"]["observations"]["comparisons"] == 0  # skipping is not a preference
    q2 = api.get("/api/preferences/calibration", headers=h).json()["comparison"]
    assert q2["id"] != comp["id"]
    r = api.post("/api/preferences/comparison", json={"comparison_id": q2["id"], "choice": "a"}, headers=h).json()
    assert r["learned"]["observations"]["comparisons"] == 1 and r["learned"]["ranker_active"]
    assert api.post("/api/preferences/comparison", json={"comparison_id": q2["id"], "choice": "b"}, headers=h).status_code == 409

    feats = {f["name"]: f for f in r["learned"]["features"]}
    assert set(feats) == set(P.PREF_FEATURES)
    assert all(f["ci95"][0] <= f["weight"] <= f["ci95"][1] for f in feats.values())

    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    assert plan["ranker"]["name"] == "bayes-pairwise-ts"
    assert plan["sessions"][0]["preference"]["sd"] >= 0
    ex = api.get(f"/api/plans/{plan['id']}/explain", headers=h).json()
    assert ex["optimization"]["details"]["bandit"]["seed"] is not None
    with SessionLocal() as db:
        imps = db.scalars(select(RecommendationImpression).where(RecommendationImpression.plan_id == plan["id"])).all()
        roles = {i.role for i in imps}
        assert "session" in roles and len([i for i in imps if i.role == "session"]) == len(plan["sessions"])
        assert all(i.policy == "bayes-pairwise-ts" for i in imps)
        # only served windows are logged: never the whole candidate list
        assert len(imps) < plan["stats"]["candidates"]


def test_feedback_events_rewards_and_revealed_preferences(api, user_headers):
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    s0 = plan["sessions"][0]
    alt = s0["alternatives"][0]
    moved = api.patch(f"/api/sessions/{s0['id']}", json={"candidate_id": alt["id"]}, headers=h)
    assert moved.status_code == 200
    api.post(f"/api/plans/{plan['id']}/accept", headers=h)

    # completion before the run starts is refused; calendar cancellation is stored without reward
    assert api.post("/api/feedback/completion", json={"session_id": s0["id"], "completed": True}, headers=h).status_code == 409
    r = api.post("/api/feedback/completion", json={"session_id": s0["id"], "completed": False, "reason": "calendar"}, headers=h).json()
    assert r["kind"] == "calendar_cancelled" and r["reward"] is None
    s1 = plan["sessions"][1]
    r = api.post("/api/feedback/completion", json={"session_id": s1["id"], "completed": False, "reason": "weather"}, headers=h).json()
    assert r["kind"] == "weather_cancelled" and r["reward"] == 0.0
    assert api.post("/api/feedback/rating", json={"session_id": s1["id"], "rating": 4}, headers=h).status_code == 201
    assert api.post("/api/feedback/interaction", json={"session_id": s1["id"], "kind": "viewed"}, headers=h).status_code == 201

    with SessionLocal() as db:
        uid = db.get(InteractionEvent, r["id"]).user_id
        kinds = [e.kind for e in db.scalars(select(InteractionEvent).where(InteractionEvent.user_id == uid))]
        assert {"moved", "accepted", "calendar_cancelled", "weather_cancelled", "rated", "viewed"} <= set(kinds)
        rewards = db.scalars(select(RewardEvent).where(RewardEvent.user_id == uid)).all()
        assert all(rw.reward_function == "v1" for rw in rewards)
        assert not [rw for rw in rewards if db.get(InteractionEvent, rw.interaction_id).kind in ("calendar_cancelled", "viewed")]
        move = db.scalars(select(PreferenceComparison).where(PreferenceComparison.user_id == uid,
                                                             PreferenceComparison.source == "session_move")).one()
        assert move.choice == "a"

    learned = api.get("/api/preferences/learned", headers=h).json()
    # latest reward per window: s1 has weather_cancelled then rated → counted once
    assert learned["observations"]["rewards"] == len(plan["sessions"])
    assert learned["interactions"]["accepted"] == len(plan["sessions"])

    other = {"X-User-Id": "someone-else"}
    assert api.post("/api/feedback/completion", json={"session_id": s1["id"], "completed": False}, headers=other).status_code == 404
    assert api.delete("/api/preferences/learned", headers=h).status_code == 400
    assert api.delete("/api/preferences/learned", params={"confirm": True}, headers=h).json()["reset"]
    assert api.get("/api/preferences/learned", headers=h).json()["observations"]["total"] == 0
