"""Monitoring: active models (user-scoped) and aggregate metrics (admin token)."""

import hmac
import statistics
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException
from sqlalchemy import func, select

from ..config import get_settings
from ..deps import DB, CurrentUser
from ..models import (
    InteractionEvent,
    ModelVersion,
    NowcastRun,
    OptimizationRun,
    Plan,
    RadarFrame,
    RecommendationImpression,
    ReplanningEvent,
    RewardEvent,
    User,
)
from ..services import preferences as prefs

router = APIRouter(prefix="/api")


@router.get("/models/active")
def models_active(user: CurrentUser, db: DB, activity: str = "run"):
    s = get_settings()
    lgbm = db.scalar(select(ModelVersion).where(ModelVersion.is_active.is_(True)).order_by(ModelVersion.created_at.desc()).limit(1))
    learned = prefs.learned_summary(db, user.id, activity, prefs.preferred_for(db, user.id, None))
    return {
        "ranking": {
            "configured": s.ranking_model,
            "active_for_you": "lgbm-lambdarank" if lgbm else learned["ranker"],
            "layers": {
                "utility-v1": "deterministic nonlinear utility (always available, fallback)",
                "bayes-pairwise-ts": f"active after {s.personalization_min_observations} feedback item(s); you have {learned['observations']['total']}",
                "lgbm-lambdarank": "trained model active" if lgbm else "not trained (needs logged feedback; LightGBM needs libomp on macOS)",
            },
            "bandit": {"exploration": s.bandit_exploration, "safe_margin": s.bandit_safe_margin},
        },
        "completion_model": {"active": False, "reason": "not trained or validated yet (Phase 6)"},
        "optimizer": {"solver": "OR-Tools CP-SAT", "mode": "goal-first lexicographic", "risk": f"CVaR α={s.cvar_alpha}, λ={s.risk_aversion}"},
        "nowcasting": {"persistence": True, "optical_flow": True, "steps": _has("pysteps"), "convlstm": False},
        "radar_provider": s.radar_provider if s.radar_enabled else "disabled",
        "ensemble": s.ensemble_model if s.ensemble_forecast_enabled else "disabled",
    }


def _has(mod: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(mod) is not None


@router.get("/metrics")
def metrics(db: DB, x_admin_token: Annotated[str | None, Header()] = None):
    token = get_settings().admin_token
    if not token:
        raise HTTPException(403, "Monitoring is disabled (set ADMIN_TOKEN)")
    if not x_admin_token or not hmac.compare_digest(x_admin_token, token):
        raise HTTPException(401, "Admin token required")
    count = lambda m: db.scalar(select(func.count()).select_from(m)) or 0  # noqa: E731
    runtimes = [r for (r,) in db.execute(select(OptimizationRun.runtime_ms).order_by(OptimizationRun.id.desc()).limit(500))]
    statuses = dict(db.execute(select(OptimizationRun.status, func.count()).group_by(OptimizationRun.status)).all())
    plans = dict(db.execute(select(Plan.status, func.count()).group_by(Plan.status)).all())
    decisions = dict(db.execute(select(ReplanningEvent.decision, func.count()).group_by(ReplanningEvent.decision)).all())
    kinds = dict(db.execute(select(InteractionEvent.kind, func.count()).group_by(InteractionEvent.kind)).all())
    return {
        "users": count(User), "plans_by_status": plans,
        "optimizer": {"runs": len(runtimes), "statuses": statuses,
                      "runtime_ms_p50": round(statistics.median(runtimes), 1) if runtimes else None,
                      "runtime_ms_max": round(max(runtimes), 1) if runtimes else None},
        "replanning": decisions, "interactions": kinds, "rewards": count(RewardEvent),
        "impressions": count(RecommendationImpression), "radar_frames": count(RadarFrame), "nowcast_runs": count(NowcastRun),
    }
