"""LambdaMART pipeline: dataset from displayed candidates only, graded labels, gates, metrics."""

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from sqlalchemy import select

from backend.db import SessionLocal
from backend.models import Plan, RecommendationImpression, User
from backend.services.candidates import FEATURE_NAMES
from backend.training import train_ranker as T

from .test_api import setup_user


def test_metrics_known_values():
    assert T.ndcg_at_k([3, 2, 0], [0.9, 0.5, 0.1], 3) == pytest.approx(1.0)
    assert T.ndcg_at_k([0, 3], [0.9, 0.1], 1) == 0.0
    assert T.mrr([0, 1, 4], [0.9, 0.8, 0.7]) == pytest.approx(1 / 3)
    assert T.pairwise_accuracy([2, 1, 1], [0.3, 0.2, 0.9]) == (1, 2)


def test_dataset_uses_only_displayed_candidates_with_graded_labels(api, user_headers):
    h = user_headers
    loc, goal = setup_user(api, h)
    plan = api.post("/api/plans", json={"location_id": loc["id"], "goal_id": goal["id"]}, headers=h).json()
    s0, s1 = plan["sessions"][0], plan["sessions"][1]
    alt = s0["alternatives"][0]
    api.patch(f"/api/sessions/{s0['id']}", json={"candidate_id": alt["id"]}, headers=h)
    api.post("/api/feedback/rating", json={"session_id": s1["id"], "rating": 4}, headers=h)
    with SessionLocal() as db:
        p = db.get(Plan, plan["id"])
        labels = T.label_candidates(db, p)
        shown = {cid for (cid,) in db.execute(select(RecommendationImpression.candidate_id).where(RecommendationImpression.plan_id == p.id))}
        assert set(labels) == shown and len(shown) < len(p.candidates)  # never-shown windows are not rows
        assert labels[alt["id"]] == 3 and labels[s0["candidate_id"]] == 0 and labels[s1["candidate_id"]] == 4
        uid = db.scalar(select(User.id).where(User.auth_subject == h["X-User-Id"]))
        groups = [g for g in T.build_dataset(db) if db.get(Plan, g["plan_id"]).user_id == uid]
        assert groups and all(len(x) == len(FEATURE_NAMES) for g in groups for x in g["X"])
        report = T.train(groups)
        assert report["eligible_for_activation"] is False and any("informative query groups" in r for r in report["reasons"])


def synthetic_groups(n=60, seed=0):
    """SYNTHETIC groups: the label depends on temp_comfort and rain chance; the 'baseline' is noisy."""
    rng = np.random.default_rng(seed)
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    i_c, i_r = FEATURE_NAMES.index("temp_comfort"), FEATURE_NAMES.index("rain_chance_max")
    out = []
    for g in range(n):
        X = rng.uniform(0, 1, (8, len(FEATURE_NAMES)))
        X[:, i_r] *= 100
        quality = X[:, i_c] - X[:, i_r] / 100
        labels = np.digitize(quality, [-0.4, 0.0, 0.3]).tolist()
        out.append({"plan_id": g, "created_at": t0 + timedelta(hours=g), "X": X.tolist(), "labels": labels,
                    "baseline": (quality + rng.normal(0, 0.6, 8)).tolist()})
    return out


def test_training_gates_and_lightgbm_or_clean_blocker():
    groups = synthetic_groups()
    report = T.train(groups)
    assert report["train_groups"] == 48 and report["valid_groups"] == 12
    try:
        import lightgbm  # noqa: F401
    except Exception:
        assert report["eligible_for_activation"] is False and any("LightGBM unavailable" in r for r in report["reasons"])
        return
    assert report["lgbm_valid"]["ndcg@3"] > report["baseline_valid"]["ndcg@3"]
    assert report["eligible_for_activation"] is True
    assert T.train(synthetic_groups(n=20))["eligible_for_activation"] is False  # too little data
