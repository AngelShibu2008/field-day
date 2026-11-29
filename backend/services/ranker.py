"""Ranker: order eligible windows by predicted preference.

Every ranker implements `score(features, preferred) -> list[float]` and has `name` and
`model_version_id`. Default and fallback: the deterministic nonlinear utility
(`services/utility.py`, absolute scores in [0, 1]). A LightGBM LambdaRank model trained offline
(`backend/training/train_ranker.py`) replaces it only when a ModelVersion is marked active;
its raw scores are relative within one request and are not probabilities.
"""

import logging
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ModelVersion
from ..schemas import PreferredConditions
from .candidates import FEATURE_NAMES
from .utility import UtilityRanker

log = logging.getLogger(__name__)


class BaselineRanker(UtilityRanker):
    """Kept for compatibility: the deterministic baseline is now the nonlinear utility."""


class LightGBMRanker:
    name = "lgbm-lambdarank"

    def __init__(self, version: ModelVersion):
        import lightgbm as lgb

        self.model_version_id = version.id
        self.feature_schema: list[str] = list(version.feature_schema)
        self.booster = lgb.Booster(model_file=str(version.artifact_uri))

    def score(self, features: list[dict[str, float]], preferred: PreferredConditions) -> list[float]:
        import numpy as np

        if not features:
            return []
        matrix = np.array(
            [[float(f.get(name, 0.0)) for name in self.feature_schema] for f in features]
        )
        return [float(s) for s in self.booster.predict(matrix)]


_cache: dict[int, LightGBMRanker] = {}


def load_active_ranker(db: Session, activity: str = "run") -> Any:
    version = db.scalar(
        select(ModelVersion)
        .where(ModelVersion.is_active.is_(True), ModelVersion.name == LightGBMRanker.name)
        .order_by(ModelVersion.created_at.desc())
        .limit(1)
    )
    if version is None or not version.artifact_uri:
        return UtilityRanker(activity)
    if set(version.feature_schema) - set(FEATURE_NAMES):
        log.warning("Model %s uses unknown features; using baseline", version.id)
        return UtilityRanker(activity)
    if version.id not in _cache:
        try:
            if not Path(version.artifact_uri).exists():
                raise FileNotFoundError(version.artifact_uri)
            _cache[version.id] = LightGBMRanker(version)
        except Exception:  # missing file, lightgbm not installed, corrupt model…
            log.exception("Could not load ranker %s; using baseline", version.id)
            return UtilityRanker(activity)
    return _cache[version.id]
