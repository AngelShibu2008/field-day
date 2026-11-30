"""Deterministic explanations generated directly from model outputs (no LLM, spec §1 and §14).

* Ranking explanations: the utility's exact per-component contributions (utility.py).
* Optimization explanations: for windows that ranked above a selected session but were not
  chosen, the specific constraint that excluded them (overlap/buffer, recovery, daily limit,
  hard weather limit) or, if none applies, that the goal was already met by a combination with
  a higher total objective.
"""

from datetime import datetime
from typing import Any

from .optimizer import Constraints, OptCandidate, conflict


def _clock(iso: str) -> str:
    t = datetime.fromisoformat(iso)
    return t.strftime("%-I:%M %p").replace(":00 ", " ")


def when(display: dict[str, Any]) -> str:
    start = datetime.fromisoformat(display["start_local"])
    return f"{start:%a %b %-d}, {_clock(display['start_local'])}–{_clock(display['end_local'])}"


def top_factors(utility: dict[str, Any] | None, n: int = 2) -> list[dict[str, Any]]:
    if not utility:
        return []
    known = [c for c in utility["components"] if c["known"] and c["weight"] > 0]
    return sorted(known, key=lambda c: -c["contribution"])[:n]


def session_explanation(candidate: Any, *, locked: bool, eligible_count: int) -> str:
    f, d = candidate.features, candidate.display
    utility = d.get("utility")
    parts: list[str] = []
    if locked:
        parts.append("Locked by you.")
        if candidate.violations:
            parts.append("You chose this time outside your weather limits: " + "; ".join(candidate.violations) + ".")
    if d.get("provisional"):
        parts.append("No forecast for this day yet, so the time is tentative and was chosen for your availability and daylight.")
        if f.get("in_preferred_time"):
            parts.append("It falls in your preferred time of day.")
        parts.append("Check the latest forecast closer to the day.")
        return " ".join(parts)
    parts.append(
        f"{d.get('condition_text')}, {round(f['temp_mean_c'])}°C (feels {round(f['feelslike_mean_c'])}°C), "
        f"{int(f['rain_chance_max'])}% rain, wind {round(f['wind_kph_max'])} kph."
    )
    if utility:
        score = f"Score {utility['total']:.2f}"
        if candidate.rank:
            score += f", ranked #{candidate.rank} of {eligible_count} windows that fit your limits"
        factors = top_factors(utility)
        if factors:
            score += ". Main reasons: " + ", ".join(f"{c['label'].lower()} (+{c['contribution']:.2f})" for c in factors)
        parts.append(score + ".")
    return " ".join(parts)


def why_not_selected(
    candidate: OptCandidate,
    selected: list[OptCandidate],
    rules: Constraints,
    labels: dict[int, str],
) -> str:
    """The first constraint that rules `candidate` out next to the chosen schedule."""
    for s in selected:
        why = conflict(candidate, s, rules)
        if why:
            return f"{why} with {labels.get(s.key, 'another session')}"
    g = rules.group_rules().get(candidate.group)
    mine = [s for s in selected if s.group == candidate.group]
    if g is not None and g.max_per_day is not None:
        same_day = [s for s in mine if s.day == candidate.day]
        if len(same_day) >= g.max_per_day:
            return f"{labels.get(same_day[0].key, 'another session')} already uses this day's limit of {g.max_per_day}"
    if g is not None and len(mine) >= g.target:
        return "the weekly goal is already met by a combination with a higher total score"
    return "not part of the highest-scoring feasible combination"
