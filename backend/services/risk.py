"""Scenario risk: per-member session feasibility, exact CVaR, risk reports, objective profiles.

For each candidate window i and ensemble member m, f[i][m] = 1 if that member's weather over
the window passes the user's hard limits (precipitation rate ≤ WET_PRECIP_MM_PER_HOUR (or the
user's max_precip_mm), wind ≤ max_wind, gust ≤ max_gust, feels-like within range), 0 if it
fails, None if the member has no data for it (unknown; the optimizer counts unknown as a
washout, which is conservative, and the report shows coverage).

Scenario loss for a schedule x:   L_m(x) = max(0, target − Σᵢ xᵢ f[i][m])     (weather shortfall)
CVaR_α(L) = min_η  η + E[max(L − η, 0)] / (1 − α)                 (Rockafellar–Uryasev)
with P(m) = 1/M. Losses are integers, so the minimizing η is one of the loss values.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from ..config import get_settings
from ..schemas import WeatherLimits
from .ensemble import ATTRIBUTION, Ensemble
from .optimizer import ScenarioModel


def window_feasibility(ens: Ensemble, start: int, end: int, limits: WeatherLimits) -> list[int | None]:
    """Member feasibility vector (delegates to the ScenarioEvaluator so semantics are shared)."""
    from .scenarios import evaluate_candidate
    from ..schemas import PreferredConditions

    return evaluate_candidate(ens, 0, start, end, {}, limits, PreferredConditions()).feasible


def window_stats(ens: Ensemble, start: int, end: int) -> dict[str, Any]:
    t = ens.times
    inst = [k for k, x in enumerate(t) if start - 1800 <= x <= end + 1800]
    prec = [k for k, x in enumerate(t) if start < x < end + 3600]
    if not inst or not prec:
        return {}

    def q(values: list[float]) -> list[float] | None:
        clean = [v for v in values if v is not None and not math.isnan(v)]
        return [round(float(x), 2) for x in np.quantile(clean, [0.1, 0.5, 0.9])] if clean else None

    temps = [np.mean([ens.members["feelslike_c"][m][k] for k in inst]) if all(ens.members["feelslike_c"][m][k] is not None for k in inst) else None for m in range(ens.size)]
    rain = [max(ens.members["precip_mm"][m][k] for k in prec) if all(ens.members["precip_mm"][m][k] is not None for k in prec) else None for m in range(ens.size)]
    wind = [max(ens.members["wind_kph"][m][k] for k in inst) if all(ens.members["wind_kph"][m][k] is not None for k in inst) else None for m in range(ens.size)]
    return {"feelslike_c_q10_50_90": q(temps), "precip_mm_per_h_q10_50_90": q(rain), "wind_kph_q10_50_90": q(wind),
            "p_wet": round(float(np.mean([r > get_settings().wet_precip_mm_per_hour for r in rain if r is not None])), 3) if any(r is not None for r in rain) else None}


def losses(selected_rows: list[list[int | None]], target: int, members: int) -> list[int]:
    out = []
    for m in range(members):
        ok = sum(1 for row in selected_rows if row[m] == 1)
        out.append(max(0, target - ok))
    return out


def cvar(loss: list[float], alpha: float) -> tuple[float, float]:
    """(VaR η*, CVaR) of an equally weighted discrete loss distribution."""
    if not loss:
        return 0.0, 0.0
    L = np.asarray(loss, dtype=float)
    best = (math.inf, 0.0)
    for eta in sorted(set(L.tolist())):
        value = eta + np.mean(np.maximum(L - eta, 0)) / (1 - alpha)
        if value < best[0] - 1e-12:
            best = (value, eta)
    return best[1], float(best[0])


# Backward-compatible name: the optimizer's scenario model (feasible, members, alpha, weight, …).
ScenarioRisk = ScenarioModel


def report(rows: dict[int, list[int | None]], selected: list[int], target: int, ens: Ensemble | None,
           alpha: float, stats: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    if ens is None or not ens.size:
        return {"method": "unavailable", "available": False, "alpha": alpha,
                "reason": "No ensemble forecast is available, so weather risk can't be estimated. "
                          "The plan uses the single deterministic forecast."}
    M = ens.size
    sel_rows = [[1 if v == 1 else 0 for v in rows[k]] for k in selected]
    L = losses(sel_rows, target, M)
    var, cv = cvar(L, alpha)
    ok_counts = [target - x for x in L]
    hist: dict[int, int] = {}
    for n in [sum(r[m] for r in sel_rows) for m in range(M)]:
        hist[n] = hist.get(n, 0) + 1
    per = []
    for k in selected:
        known = [v for v in rows[k] if v is not None]
        per.append({"candidate_id": k, "p_feasible": round(sum(known) / len(known), 3) if known else None,
                    "coverage": round(len(known) / M, 3), **((stats or {}).get(k, {}))})
    return {
        "method": "ensemble-cvar", "available": True, "alpha": alpha, "members": M, "model": ens.model,
        "ensemble_snapshot_id": ens.snapshot_id, "retrieved_at": ens.retrieved_at, "attribution": ATTRIBUTION,
        "scenario_probability": "1/M per member (ensemble members are exchangeable)",
        "expected_shortfall": round(float(np.mean(L)), 3), "var": var, "cvar": round(cv, 3),
        "p_goal_met": round(float(np.mean([x == 0 for x in L])), 3),
        "expected_sessions_ok": round(float(np.mean(ok_counts)), 3),
        "sessions_ok_distribution": [{"sessions": n, "members": c, "probability": round(c / M, 3)} for n, c in sorted(hist.items())],
        "sessions": per,
    }


# ── Objective profiles for alternative schedules ───────────────────────────

PROFILES: dict[str, dict[str, Any]] = {
    "balanced": {"label": "Balanced", "description": "Your preferences, moderate weather risk, keeps accepted runs when close."},
    "weather_first": {"label": "Weather first", "description": "Only weather comfort counts; time of day is ignored."},
    "convenience_first": {"label": "Convenience first", "description": "Your preferred times and sooner days; weather risk ignored (hard limits still apply)."},
    "reliability_first": {"label": "Reliability first", "description": "Windows most likely to stay dry and calm across ensemble members; strongly risk-averse."},
    "stability_first": {"label": "Stability first", "description": "Change as little as possible from your current plan."},
}


def profile_params(profile: str) -> tuple[float, float]:
    """(risk aversion λ, stability weight β) for a profile."""
    s = get_settings()
    return {
        "balanced": (s.risk_aversion, s.stability_weight),
        "weather_first": (s.risk_aversion, s.stability_weight * 0.5),
        "convenience_first": (0.0, s.stability_weight * 0.5),
        "reliability_first": (max(3 * s.risk_aversion, 1.5), s.stability_weight * 0.5),
        "stability_first": (s.risk_aversion, max(1.0, 3 * s.stability_weight)),
    }[profile]


def profile_score(profile: str, base: float, utility: dict[str, Any] | None, days_ahead: float, horizon: int,
                  p_feasible: float | None) -> float:
    comps = {c["name"]: c for c in (utility or {}).get("components", [])}
    if profile == "weather_first" and comps:
        w = [(c["weight"], c["score"]) for n, c in comps.items() if n != "time_of_day"]
        total = sum(x for x, _ in w) or 1.0
        conf = (utility or {}).get("confidence", 1.0)
        return sum(x * y for x, y in w) / total * conf
    if profile == "convenience_first":
        tod = comps.get("time_of_day", {}).get("score", 0.25)
        return 0.6 * tod + 0.4 * max(0.0, 1 - days_ahead / max(horizon, 1))
    if profile == "reliability_first" and p_feasible is not None:
        return base * p_feasible
    return base


def stability_bonus(hours_until: float, weight: float) -> float:
    """Bonus for keeping an accepted session; near-term sessions weigh more (changes hurt more)."""
    s = get_settings()
    return weight * (0.25 + 0.75 * math.exp(-max(hours_until, 0) / s.stability_tau_hours))
