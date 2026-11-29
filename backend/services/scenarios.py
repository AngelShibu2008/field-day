"""ScenarioEvaluator: candidate × ensemble-member weather evaluation.

For candidate window c = [start, end) and member w, using only that member's trajectory:
  * instantaneous variables (temperature, apparent temperature, wind, gust): hours t with
    start − 30 min ≤ t ≤ end + 30 min (nearest hourly values around the window);
  * precipitation (sum over the hour ending at t): hours with start < t < end + 1 h, so every
    hour that overlaps the window counts; exposure = Σ mmₜ · overlapₜ / 1 h.
  q[c,w] = 1 if every hard limit holds in member w (precipitation rate ≤ the user's
           max_precip_mm or WET_PRECIP_MM_PER_HOUR; wind ≤ max_wind; gust ≤ max_gust if set;
           feels-like within range), 0 if one fails, None if the member lacks data.
  u[c,w] = Layer-A utility with member weather: Gaussian comfort of mean feels-like,
           precipitation score (1 − wet)·exp(−mm/2), wind score of max(wind, 0.7·gust),
           daylight and time-of-day from the candidate's own features. Realized utility
           q·u (a washed-out session is worth 0).
  loss[c,w] = 1 − q (the session is lost in that member).

Summaries: expected utility Σ p_w q u (over members with data), feasibility *fraction*
(an ensemble frequency, NOT a calibrated probability — no calibration has been validated),
expected precipitation exposure, utility standard deviation (uncertainty), coverage.
Columns are the ensemble's `member_ids` and are identical for every candidate.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from ..config import get_settings
from ..schemas import PreferredConditions, WeatherLimits
from .ensemble import EnsembleForecast
from .utility import daylight_score, precipitation_score, temperature_comfort, weights_for, wind_score


@dataclass
class CandidateScenarios:
    key: int
    feasible: list[int | None]
    utility: list[float | None]  # utility if held
    realized: list[float | None]  # q · u
    precip_mm: list[float | None]
    wind_max: list[float | None]
    gust_max: list[float | None]
    feels_mean: list[float | None]
    loss: list[int | None]
    summary: dict[str, Any] = field(default_factory=dict)


@dataclass
class ScenarioMatrix:
    member_ids: list[str]
    probabilities: list[float]
    candidates: dict[int, CandidateScenarios]
    metadata: dict[str, Any]

    def feasible_matrix(self) -> dict[int, list[int]]:
        """0/1 rows for the optimizer; unknown → 0 (conservative)."""
        return {k: [1 if v == 1 else 0 for v in c.feasible] for k, c in self.candidates.items()}

    def utility_matrix(self) -> dict[int, list[float]]:
        return {k: [max(0.0, min(1.0, v)) if v is not None else 0.0 for v in c.realized] for k, c in self.candidates.items()}


def _hours(times: list[int], start: int, end: int) -> tuple[list[int], list[tuple[int, float]]]:
    inst = [k for k, t in enumerate(times) if start - 1800 <= t <= end + 1800]
    prec = [(k, (min(t, end) - max(t - 3600, start)) / 3600) for k, t in enumerate(times) if start < t < end + 3600]
    return inst, [(k, f) for k, f in prec if f > 0]


def evaluate_candidate(ens: EnsembleForecast, key: int, start: int, end: int, features: dict[str, float],
                       limits: WeatherLimits, preferred: PreferredConditions, activity: str = "run") -> CandidateScenarios:
    s = get_settings()
    wet = limits.max_precip_mm if limits.max_precip_mm is not None else s.wet_precip_mm_per_hour
    inst, prec = _hours(ens.times, start, end)
    w = weights_for(preferred, activity)
    total_w = sum(w.values()) or 1.0
    daylight = daylight_score(None if features.get("daylight_missing") else features.get("daylight_margin_min"))
    tod = 1.0 if features.get("in_preferred_time") else 0.25
    out = CandidateScenarios(key, [], [], [], [], [], [], [], [])
    M = ens.size
    for m in range(M):
        def vals(var, idx):
            return [ens.members[var][m][k] for k in idx]

        feels, wind, gust = vals("feelslike_c", inst), vals("wind_kph", inst), vals("gust_kph", inst)
        rain = [(ens.members["precip_mm"][m][k], f) for k, f in prec]
        needed = feels + wind + [r for r, _ in rain] + (gust if limits.max_gust_kph is not None else [])
        if not inst or not prec or any(v is None for v in needed):
            for lst in (out.feasible, out.utility, out.realized, out.precip_mm, out.wind_max, out.gust_max, out.feels_mean, out.loss):
                lst.append(None)
            continue
        f_mean = sum(feels) / len(feels)
        exposure = sum(r * f for r, f in rain)
        rate = max(r for r, _ in rain)
        wmax = max(wind)
        gmax = max(g for g in gust if g is not None) if any(g is not None for g in gust) else None
        ok = (rate <= wet and wmax <= limits.max_wind_kph and min(feels) >= limits.min_feelslike_c
              and max(feels) <= limits.max_feelslike_c and (limits.max_gust_kph is None or (gmax is not None and gmax <= limits.max_gust_kph)))
        comps = {
            "temperature": temperature_comfort(f_mean, preferred),
            "precipitation": precipitation_score(100.0 if rate > wet else 0.0, exposure),
            "wind": wind_score(wmax, gmax),
            "daylight": daylight,
            "time_of_day": tod,
        }
        u = sum(w[n] * comps[n] for n in comps) / total_w
        q = 1 if ok else 0
        out.feasible.append(q)
        out.utility.append(round(u, 6))
        out.realized.append(round(q * u, 6))
        out.precip_mm.append(round(exposure, 4))
        out.wind_max.append(wmax)
        out.gust_max.append(gmax)
        out.feels_mean.append(round(f_mean, 3))
        out.loss.append(1 - q)
    known = [i for i, q in enumerate(out.feasible) if q is not None]
    if known:
        realized = [out.realized[i] for i in known]
        mean_u = sum(realized) / len(known)
        out.summary = {
            "expected_utility": round(mean_u, 4),
            "utility_sd": round(math.sqrt(sum((x - mean_u) ** 2 for x in realized) / len(known)), 4),
            "feasibility_fraction": round(sum(out.feasible[i] for i in known) / len(known), 4),
            "expected_precip_mm": round(sum(out.precip_mm[i] for i in known) / len(known), 4),
            "max_wind_kph_median": sorted(out.wind_max[i] for i in known)[len(known) // 2],
            "coverage": round(len(known) / M, 4),
            "note": "ensemble frequency, not a calibrated probability",
        }
    else:
        out.summary = {"expected_utility": None, "feasibility_fraction": None, "coverage": 0.0,
                       "note": "no ensemble data for this window"}
    return out


def evaluate(ens: EnsembleForecast, windows: list[tuple[int, int, int, dict[str, float]]], limits: WeatherLimits,
             preferred: PreferredConditions, activity: str = "run") -> ScenarioMatrix:
    """`windows`: (key, start, end, features). Uniform member weights 1/M (stated assumption)."""
    cands = {k: evaluate_candidate(ens, k, s, e, f, limits, preferred, activity) for k, s, e, f in windows}
    for c in cands.values():
        assert len(c.feasible) == ens.size, "scenario columns must align with ensemble members"
    return ScenarioMatrix(list(ens.member_ids), [1 / ens.size] * ens.size, cands,
                          {**ens.metadata(), "weights": "uniform 1/M (assumption: ensemble members are exchangeable)"})
