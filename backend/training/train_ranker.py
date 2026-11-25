"""LambdaMART (LightGBM `lambdarank`) training pipeline — gated, off until the data supports it.

    python -m backend.training.train_ranker                 # build dataset, train, report; never activates
    python -m backend.training.train_ranker --activate      # activates only if every gate passes
    python -m backend.training.train_ranker --activity tennis

Dataset (only legitimate, logged interactions):
* one query group per plan (= one recommendation request);
* rows = candidates that were actually DISPLAYED (`recommendation_impressions`). Candidates
  never shown are excluded — they are not negatives;
* features = the candidate's feature snapshot stored at recommendation time (no leakage);
* graded labels from interaction events (latest per candidate wins):
      completed 4 · rated r (0–4) · moved-to / added 3 · accepted 2 · shown, no action 1 ·
      moved-away-from / removed 0 · weather/calendar cancellations 1 (not a preference signal);
* a group is informative only with ≥ 2 rows and ≥ 2 distinct labels.
Chronological split: earliest 80 % of groups train, newest 20 % validate.
Metrics on validation: NDCG@3, NDCG@5, MRR (first top-label item), pairwise accuracy — for
LambdaMART and for the deterministic utility baseline on the same groups.
Activation gates (all required): ≥ MIN_GROUPS informative groups, ≥ MIN_VALID validation
groups, and LambdaMART NDCG@3 ≥ baseline + MIN_GAIN. Raw LambdaMART scores are relative
within a request and are never interpreted as probabilities.
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import SessionLocal, init_db
from ..models import Candidate, InteractionEvent, ModelVersion, Plan, RecommendationImpression
from ..services.candidates import FEATURE_NAMES

MIN_GROUPS = 40
MIN_VALID = 8
MIN_GAIN = 0.02
LABELS = {"completed": 4, "moved_to": 3, "added": 3, "accepted": 2, "shown": 1, "weather_cancelled": 1,
          "calendar_cancelled": 1, "not_completed": 1, "moved_from": 0, "rejected": 0}


# ── Metrics ────────────────────────────────────────────────────────────────


def ndcg_at_k(labels: list[float], scores: list[float], k: int) -> float:
    order = np.argsort(-np.asarray(scores, dtype=float), kind="stable")[:k]
    gains = (2.0 ** np.asarray(labels, dtype=float)[order] - 1) / np.log2(np.arange(2, len(order) + 2))
    ideal = np.sort(np.asarray(labels, dtype=float))[::-1][:k]
    ideal_gains = (2.0 ** ideal - 1) / np.log2(np.arange(2, len(ideal) + 2))
    return float(gains.sum() / ideal_gains.sum()) if ideal_gains.sum() > 0 else 0.0


def mrr(labels: list[float], scores: list[float]) -> float:
    top = max(labels)
    order = np.argsort(-np.asarray(scores, dtype=float), kind="stable")
    for rank, i in enumerate(order, start=1):
        if labels[i] == top:
            return 1.0 / rank
    return 0.0


def pairwise_accuracy(labels: list[float], scores: list[float]) -> tuple[int, int]:
    good = total = 0
    for i in range(len(labels)):
        for j in range(i + 1, len(labels)):
            if labels[i] == labels[j]:
                continue
            total += 1
            hi, lo = (i, j) if labels[i] > labels[j] else (j, i)
            good += scores[hi] > scores[lo]
    return good, total


def evaluate(groups: list[dict[str, Any]], key: str) -> dict[str, float]:
    if not groups:
        return {}
    good = total = 0
    for g in groups:
        a, b = pairwise_accuracy(g["labels"], g[key])
        good, total = good + a, total + b
    return {"ndcg@3": round(float(np.mean([ndcg_at_k(g["labels"], g[key], 3) for g in groups])), 4),
            "ndcg@5": round(float(np.mean([ndcg_at_k(g["labels"], g[key], 5) for g in groups])), 4),
            "mrr": round(float(np.mean([mrr(g["labels"], g[key]) for g in groups])), 4),
            "pairwise_accuracy": round(good / total, 4) if total else None, "groups": len(groups)}


# ── Dataset ────────────────────────────────────────────────────────────────


def label_candidates(db: Session, plan: Plan) -> dict[int, int]:
    """Graded label per displayed candidate of this plan (displayed only)."""
    shown = {cid for (cid,) in db.execute(select(RecommendationImpression.candidate_id).where(RecommendationImpression.plan_id == plan.id))}
    labels = {cid: LABELS["shown"] for cid in shown}
    events = db.scalars(select(InteractionEvent).where(InteractionEvent.plan_id == plan.id).order_by(InteractionEvent.id))
    for e in events:
        cid = e.candidate_id
        if e.kind == "moved":
            src = (e.details or {}).get("from_candidate_id")
            if src in labels:
                labels[src] = LABELS["moved_from"]
            if cid in labels:
                labels[cid] = LABELS["moved_to"]
        elif e.kind == "rated" and cid in labels and (e.details or {}).get("rating") is not None:
            labels[cid] = int(e.details["rating"])
        elif cid in labels and e.kind in LABELS:
            labels[cid] = LABELS[e.kind]
    return labels


def build_dataset(db: Session, activity: str | None = None) -> list[dict[str, Any]]:
    groups = []
    for plan in db.scalars(select(Plan).order_by(Plan.created_at, Plan.id)):
        labels = label_candidates(db, plan)
        if len(labels) < 2 or len(set(labels.values())) < 2:
            continue
        rows = [c for c in db.scalars(select(Candidate).where(Candidate.id.in_(labels)))]
        if activity is not None:
            from ..services.planner import goal_for

            rows = [c for c in rows if goal_for(plan, c).activity == activity]
            if len(rows) < 2 or len({labels[c.id] for c in rows}) < 2:
                continue
        rows.sort(key=lambda c: c.id)
        groups.append({
            "plan_id": plan.id, "created_at": plan.created_at,
            "X": [[float(c.features.get(n, 0.0)) for n in FEATURE_NAMES] for c in rows],
            "labels": [labels[c.id] for c in rows],
            "baseline": [float((c.display.get("utility") or {}).get("total", c.score or 0.0)) for c in rows],
        })
    return groups


def chronological_split(groups: list[dict[str, Any]], valid_fraction: float = 0.2) -> tuple[list, list]:
    groups = sorted(groups, key=lambda g: (g["created_at"], g["plan_id"]))
    n_valid = max(1, int(round(len(groups) * valid_fraction))) if groups else 0
    return groups[: len(groups) - n_valid], groups[len(groups) - n_valid:]


def train(groups: list[dict[str, Any]], *, seed: int = 7) -> dict[str, Any]:
    """Train and validate; returns a report with an `eligible_for_activation` verdict and reasons."""
    report: dict[str, Any] = {"groups": len(groups), "gates": {"min_groups": MIN_GROUPS, "min_valid": MIN_VALID, "min_gain": MIN_GAIN}}
    reasons = []
    if len(groups) < MIN_GROUPS:
        reasons.append(f"only {len(groups)} informative query groups (need {MIN_GROUPS})")
    tr, va = chronological_split(groups)
    report["train_groups"], report["valid_groups"] = len(tr), len(va)
    if len(va) < MIN_VALID:
        reasons.append(f"only {len(va)} validation groups (need {MIN_VALID})")
    report["baseline_valid"] = evaluate(va, "baseline")
    if not tr or not va:
        report.update(eligible_for_activation=False, reasons=reasons or ["no data"], model=None)
        return report
    try:
        import lightgbm as lgb
    except Exception as exc:  # e.g. libomp missing on macOS
        reasons.append(f"LightGBM unavailable ({type(exc).__name__}); install llvm-openmp (conda-forge) or libomp")
        report.update(eligible_for_activation=False, reasons=reasons, model=None)
        return report
    X = np.array([x for g in tr for x in g["X"]])
    y = np.array([lab for g in tr for lab in g["labels"]])
    model = lgb.LGBMRanker(objective="lambdarank", n_estimators=200, learning_rate=0.05, num_leaves=15,
                           min_child_samples=5, random_state=seed, verbose=-1)
    model.fit(X, y, group=[len(g["labels"]) for g in tr])
    for g in va:
        g["lgbm"] = [float(s) for s in model.predict(np.array(g["X"]))]
    report["lgbm_valid"] = evaluate(va, "lgbm")
    gain = report["lgbm_valid"]["ndcg@3"] - report["baseline_valid"]["ndcg@3"]
    report["ndcg@3_gain"] = round(gain, 4)
    if gain < MIN_GAIN:
        reasons.append(f"validation NDCG@3 gain {gain:.3f} < {MIN_GAIN}")
    report.update(eligible_for_activation=not reasons, reasons=reasons, model=model)
    return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--activate", action="store_true", help="activate only if every gate passes")
    ap.add_argument("--activity", default=None)
    a = ap.parse_args()
    init_db()
    with SessionLocal() as db:
        groups = build_dataset(db, a.activity)
        report = train(groups)
        model = report.pop("model")
        out = {k: v for k, v in report.items()}
        if a.activate and report["eligible_for_activation"] and model is not None:
            s = get_settings()
            s.model_dir.mkdir(parents=True, exist_ok=True)
            path = Path(s.model_dir) / f"lgbm_{int(datetime.now(timezone.utc).timestamp())}.txt"
            model.booster_.save_model(str(path))
            for mv in db.scalars(select(ModelVersion).where(ModelVersion.is_active.is_(True))):
                mv.is_active = False
            db.add(ModelVersion(name="lgbm-lambdarank", artifact_uri=str(path), feature_schema=FEATURE_NAMES,
                                metrics={k: v for k, v in out.items() if k != "gates"}, is_active=True))
            db.commit()
            out["activated"] = str(path)
        else:
            out["activated"] = False
        print(json.dumps(out, indent=1, default=str))


if __name__ == "__main__":
    main()
