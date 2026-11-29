"""SIMULATED evaluation of Phase 4 learning (synthetic users; not real-world results).

    python -m backend.evaluation.preference_sim            # prints a JSON report
    python -m backend.evaluation.preference_sim --users 50 --questions 10 --rounds 40

1. Active vs random comparisons: a simulated user with a hidden θ* answers Bradley–Terry
   questions (P(A ≻ B) = σ(θ*·Δφ)). After each answer we measure the pairwise accuracy of the
   posterior mean on 500 held-out pairs and the cosine similarity between θ̂ and θ*.
2. Thompson sampling vs greedy vs the static prior: each round offers 30 random windows; the
   policy recommends one, the user gives a reward N(u*(c), 0.15²); regret = best u* − chosen u*.

Everything is seeded; same arguments → identical numbers.
"""

from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import numpy as np

from ..services import preferences as P

WINDOWS = 40


def random_phis(rng: np.random.Generator, n: int) -> np.ndarray:
    weather = rng.uniform(0, 1, (n, len(P.WEATHER)))
    buckets = np.zeros((n, len(P.BUCKETS)))
    which = rng.integers(0, len(P.BUCKETS) + 1, n)  # last value = outside every bucket
    for r, b in enumerate(which):
        if b < len(P.BUCKETS):
            buckets[r, b] = 1
    return np.hstack([weather, buckets])


def true_theta(rng: np.random.Generator) -> np.ndarray:
    return rng.normal(0, P.PRIOR_SD, P.D)


def flat_prior() -> P.Prior:
    """A prior that knows nothing about this simulated user (mean 0)."""
    return P.Prior(np.zeros(P.D), 0.0)


def pairwise_accuracy(theta_hat: np.ndarray, theta: np.ndarray, test: np.ndarray) -> float:
    pred, truth = np.sign(test @ theta_hat), np.sign(test @ theta)
    return float(np.mean(np.where(pred == 0, 0.5, pred == truth)))  # a tie scores as a coin flip


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(a @ b / max(np.linalg.norm(a) * np.linalg.norm(b), 1e-12))


def run_calibration(users: int, questions: int, seed: int) -> dict:
    curves = {"active": np.zeros((users, questions + 1)), "random": np.zeros((users, questions + 1))}
    cos = {"active": np.zeros(users), "random": np.zeros(users)}
    for u in range(users):
        rng_user = np.random.default_rng(seed + u)
        theta = true_theta(rng_user)
        phis = random_phis(rng_user, WINDOWS)
        test_a, test_b = random_phis(rng_user, 500), random_phis(rng_user, 500)
        test = test_a - test_b
        for strategy in ("active", "random"):
            rng = np.random.default_rng(seed * 31 + u)  # same answer noise stream for both
            prior, obs, asked = flat_prior(), P.Observations(), []
            post = P.fit(prior, obs)
            curves[strategy][u, 0] = pairwise_accuracy(post.theta, theta, test)
            windows = [SimpleNamespace(start=i) for i in range(WINDOWS)]
            for q in range(questions):
                if strategy == "active":
                    pick = P.choose_pair(post, windows, asked, seed=seed + 1000 * u + q, phis=phis.tolist())
                    ia, ib = (pick["index_a"], pick["index_b"]) if pick else tuple(rng.choice(WINDOWS, 2, replace=False))
                else:
                    ia, ib = rng.choice(WINDOWS, 2, replace=False)
                d = phis[ia] - phis[ib]
                a_wins = rng.random() < float(P._sigmoid(np.array(theta @ d)))
                obs.diffs.append((d if a_wins else -d).tolist())
                obs.weights.append(1.0)
                asked.append(SimpleNamespace(start_a=int(ia), start_b=int(ib), phi_a=phis[ia].tolist(), phi_b=phis[ib].tolist()))
                post = P.fit(prior, obs)
                curves[strategy][u, q + 1] = pairwise_accuracy(post.theta, theta, test)
            cos[strategy][u] = cosine(post.theta, theta)
    return {
        "setting": {"users": users, "questions": questions, "windows": WINDOWS, "seed": seed},
        "pairwise_accuracy_mean": {k: [round(float(x), 4) for x in v.mean(axis=0)] for k, v in curves.items()},
        "final_cosine_mean": {k: round(float(v.mean()), 4) for k, v in cos.items()},
    }


def run_bandit(users: int, rounds: int, seed: int, exploration: float = 1.0) -> dict:
    regret = {"thompson": np.zeros((users, rounds)), "greedy": np.zeros((users, rounds)), "prior_only": np.zeros((users, rounds))}
    for u in range(users):
        rng_user = np.random.default_rng(seed + 10_000 + u)
        theta = true_theta(rng_user)
        offers = [random_phis(rng_user, 30) for _ in range(rounds)]
        noise = rng_user.normal(0, 0.15, rounds)
        for policy in regret:
            prior, obs = flat_prior(), P.Observations()
            post = P.fit(prior, obs)
            for t in range(rounds):
                X = offers[t]
                true_u = X @ theta / P.SCALE
                if policy == "thompson":
                    sample = np.random.default_rng(seed * 7 + 97 * u + t)
                    L = np.linalg.cholesky(post.theta_cov + 1e-12 * np.eye(P.D))
                    th = post.theta + exploration * L @ sample.standard_normal(P.D)
                else:
                    th = post.theta
                k = int(np.argmax(X @ th))
                regret[policy][u, t] = float(true_u.max() - true_u[k])
                if policy != "prior_only":
                    obs.phis.append(X[k].tolist())
                    obs.rewards.append(float(true_u[k] + noise[t]))
                    post = P.fit(prior, obs)
    return {
        "setting": {"users": users, "rounds": rounds, "offers_per_round": 30, "reward_noise_sd": 0.15,
                    "exploration": exploration, "seed": seed},
        "cumulative_regret_mean": {k: round(float(v.sum(axis=1).mean()), 4) for k, v in regret.items()},
        "last10_regret_mean": {k: round(float(v[:, -10:].mean()), 4) for k, v in regret.items()},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=50)
    ap.add_argument("--questions", type=int, default=10)
    ap.add_argument("--rounds", type=int, default=40)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--profiles", action="store_true", help="activity-specific evaluation over archetypes and seeds")
    ap.add_argument("--seeds", type=int, default=5)
    a = ap.parse_args()
    if a.profiles:
        print(json.dumps(run_activity_profiles(a.seeds, a.questions), indent=2))
        return
    print(json.dumps({"label": "SIMULATED (synthetic users)", "calibration": run_calibration(a.users, a.questions, a.seed),
                      "bandit": run_bandit(a.users, a.rounds, a.seed)}, indent=2))



# ── Activity-specific personalization (multiple profiles × seeds) ───────────

# Simulated archetypes: θ* per activity (weights on temperature, precipitation, wind, daylight,
# morning, midday, afternoon, evening), before per-user noise. SIMULATED, not measured.
PROFILES = {
    "heat-averse runner": {"run": [3, 2, 1, 0.5, 2, -1, -1, 0.5]},
    "wind-sensitive tennis player": {"tennis": [1, 3, 4, 1, 0, 1, 1, 0.5]},
    "rain-tolerant walker": {"walk": [2, 0.3, 0.5, 1, 1, 1, 0, 0]},
    "evening photographer": {"photography": [0.5, 3, 1, 3, -1, -1, 0, 3]},
}


def run_activity_profiles(seeds: int = 5, questions: int = 10, seed0: int = 100) -> dict:
    """Per simulated user: two activities with different hidden preferences (an archetype for each).
    Compare (a) activity-specific posteriors (what Sunpocket does) with (b) one pooled posterior,
    each trained on the same answers (questions per activity), on held-out pairs per activity."""
    from itertools import combinations

    archetypes = [(a, np.array(w, dtype=float)) for prof in PROFILES.values() for a, w in prof.items()]
    pairs = list(combinations(range(len(archetypes)), 2))
    results = {"specific": [], "pooled": [], "prior_only": []}
    for s in range(seeds):
        for i, j in pairs:
            rng = np.random.default_rng(seed0 + 1000 * s + 10 * i + j)
            acts = [archetypes[i], archetypes[j]]
            thetas = [w + rng.normal(0, 0.5, P.D) for _, w in acts]
            data = []
            for k, theta in enumerate(thetas):
                X = random_phis(rng, 2 * questions)
                diffs = X[:questions] - X[questions:]
                obs = []
                for d in diffs:
                    win = rng.random() < float(P._sigmoid(np.array(theta @ d)))
                    obs.append((d if win else -d).tolist())
                test = random_phis(rng, 300) - random_phis(rng, 300)
                data.append((obs, test))
            pooled = P.Observations(diffs=[d for obs, _ in data for d in obs], weights=[1.0] * sum(len(o) for o, _ in data))
            post_pooled = P.fit(flat_prior(), pooled)
            for k, theta in enumerate(thetas):
                obs, test = data[k]
                post_k = P.fit(flat_prior(), P.Observations(diffs=obs, weights=[1.0] * len(obs)))
                results["specific"].append(pairwise_accuracy(post_k.theta, theta, test))
                results["pooled"].append(pairwise_accuracy(post_pooled.theta, theta, test))
                results["prior_only"].append(0.5)
    return {"label": "SIMULATED users (archetypes + noise)", "archetypes": list(PROFILES), "seeds": seeds,
            "questions_per_activity": questions, "users": seeds * len(pairs),
            "held_out_pairwise_accuracy": {k: {"mean": round(float(np.mean(v)), 4), "sd": round(float(np.std(v)), 4), "n": len(v)}
                                           for k, v in results.items()}}


if __name__ == "__main__":
    main()
