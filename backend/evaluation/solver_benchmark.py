"""SYNTHETIC solver comparison (seeded random instances; not real-world results).

    python -m backend.evaluation.solver_benchmark --instances 40 --seed 11

Each instance: 7 days, 3–6 candidate windows per day (30–90 min, prep/travel buffers), scores
U(0, 1), target 3–5 sessions, recovery 0–12 h, daily limit 1 or 2. Weather scenarios: M = 20
members; each member is wet on whole half-day blocks with a per-block probability drawn once per
instance, so windows in the same block share fate within a member (correlated, like real
ensemble trajectories). Every solver is evaluated with the same exact metrics.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics

from ..services import alternatives, optimizer


def instance(rng: random.Random):
    cands, k = [], 0
    for day in range(7):
        for _ in range(rng.randint(3, 6)):
            start = day * 86400 + rng.randint(6 * 4, 19 * 4) * 900
            dur = rng.choice([30, 45, 60, 90]) * 60
            before, after = rng.choice([0, 600, 1200]), rng.choice([0, 600])
            cands.append(optimizer.OptCandidate(k, start, start + dur, f"d{day}", round(rng.random(), 4), False,
                                                start - before, start + dur + after))
            k += 1
    rules = optimizer.Constraints(rng.randint(3, 5), rng.choice([1, 2]), rng.choice([0, 240, 720]))
    M = 20
    blocks = {(d, h): rng.choice([0.05, 0.2, 0.5, 0.8]) for d in range(7) for h in (0, 1)}
    wet = {(d, h, m): rng.random() < p for (d, h), p in blocks.items() for m in range(M)}
    feas = {c.key: [0 if wet[(int(c.day[1:]), int((c.start_epoch % 86400) >= 13 * 3600), m)] else 1 for m in range(M)] for c in cands}
    util = {c.key: [c.score * f for f in feas[c.key]] for c in cands}
    scen = optimizer.ScenarioModel(feas, M, 0.9, 0.5, utilities=util)
    current = rng.sample([c.key for c in cands], rules.target)
    bonus = {key: 0.3 for key in current}
    return cands, rules, scen, bonus


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--instances", type=int, default=40)
    ap.add_argument("--seed", type=int, default=11)
    a = ap.parse_args()
    rows: dict[str, list[dict]] = {}
    for i in range(a.instances):
        cands, rules, scen, bonus = instance(random.Random(a.seed * 1000 + i))
        for r in alternatives.compare_solvers(cands, rules, scen, bonus, time_limit=10):
            rows.setdefault(r["solver"], []).append(r)
    summary = {}
    for name, rs in rows.items():
        summary[name] = {
            "instances": len(rs),
            "mean_scheduled": round(statistics.mean(r["scheduled"] for r in rs), 3),
            "total_violations": sum(r["violations"] for r in rs),
            "mean_utility": round(statistics.mean(r["utility"] for r in rs), 4),
            "mean_expected_scenario_utility": round(statistics.mean(r["expected_utility"] for r in rs), 4),
            "mean_expected_feasible_sessions": round(statistics.mean(r["expected_feasible_sessions"] for r in rs), 4),
            "mean_scenario_shortfall": round(statistics.mean(r["scenario_shortfall"] for r in rs), 4),
            "mean_cvar": round(statistics.mean(r["cvar"] for r in rs), 4),
            "mean_p_goal_met": round(statistics.mean(r["p_goal_met"] for r in rs), 4),
            "median_runtime_ms": round(statistics.median(r["runtime_ms"] for r in rs), 1),
            "statuses": sorted({r["status"] for r in rs}),
            "lexicographic_optimal": sum(1 for r in rs if r.get("lexicographic_optimal")),
        }
    print(json.dumps({"label": "SYNTHETIC (seeded random instances)", "seed": a.seed, "summary": summary}, indent=2))


if __name__ == "__main__":
    main()
