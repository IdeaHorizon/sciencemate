"""Paired endpoints. The denominator is the assignment key, never the returned ballots."""

from collections import Counter, defaultdict
from random import Random
from statistics import fmean

import numpy as np

from core.research_learning import digest, required

PAIR = ("stream", "family", "task")
OPTIONS = {"left": 1, "right": -1, "tie": 0, "neither": 0, "unknown": None}


def index(rows, fields):
    result = {}
    for row in rows:
        key = tuple(required(row.get(k)) for k in fields)
        if key in result:
            raise ValueError(f"duplicate {fields}")
        result[key] = row
    return result


def blind_pairs(proposals, *, seed):
    """Custodian supplies a private seed and scrubbed proposals, a always denotes treatment."""
    if type(seed) not in (int, str):
        raise ValueError("private seed required")
    rng = Random(seed)
    public, key = [], []
    for coords, row in index(proposals, PAIR).items():
        pair_id = digest([seed, *coords])[:24]
        left, right = (required(row.get(k), 8000) for k in ("a", "b"))
        a_left = bool(rng.getrandbits(1))
        if not a_left:
            left, right = right, left
        public.append(dict(id=pair_id, left=left, right=right))
        key.append(dict(zip(PAIR, coords), id=pair_id, a_left=a_left))
    rng.shuffle(public)
    return public, key


def _interval(x):
    """A pending judgment has the full range, never the same value as a tie."""
    return (-1, 1) if x is None else (x, x)


def _evidence(a, b):
    for x in (a, b):
        if x is not None and (type(x) is not int or x not in (0, 1)):
            raise ValueError("evidence must be 0, 1 or null")
    return ((a or 0) - (1 if b is None else b), (1 if a is None else a) - (b or 0))


def _cell_means(cells):
    streams, families = (sorted(set(axis)) for axis in zip(*cells, strict=True))
    if len(streams) * len(families) != len(cells):
        raise ValueError("expected a complete history stream × target family grid")
    # First average votes within a task, then tasks within each family. Missing
    # observations still contribute bounds. Replicating votes never changes n.
    return np.array([[np.mean(cells[s, f], axis=0) for f in families] for s in streams])


def _crossed(grid, alpha, seed, draws):
    """Resample whole rows and columns together across outcomes, keeping all pairings."""
    m, n, w = grid.shape
    rng = np.random.default_rng(seed)
    result = np.empty((draws, w))
    # Multinomial weights are equivalent to drawing cluster IDs with replacement.
    for start in range(0, draws, 128):
        size = min(128, draws - start)
        rows = rng.multinomial(m, [1 / m] * m, size=size) / m
        cols = rng.multinomial(n, [1 / n] * n, size=size) / n
        for i in range(w):
            result[start : start + size, i] = np.sum((rows @ grid[:, :, i]) * cols, axis=1)
    return np.quantile(result, [alpha, 1 - alpha], axis=0)


def score_pairs(key, votes, outcomes, *, reviewers):
    """Exploratory endpoint summaries only. Does not certify temporal order or growth."""
    return paired(key, votes, outcomes, reviewers=reviewers)


def paired(key, votes, outcomes, *, reviewers, bootstrap=None):
    assignments = index(key, PAIR)
    pair_ids = index(key, ("id",))
    reviewers = [required(r) for r in reviewers]
    if not assignments or not reviewers or len(set(reviewers)) != len(reviewers):
        raise ValueError("expected assigned pairs and unique reviewers")
    ballots = index(votes, ("id", "reviewer"))
    evidence = index(outcomes, PAIR)
    if set(evidence) - set(assignments):
        raise ValueError("unassigned outcome")
    for (p, r), ballot in ballots.items():
        if (p,) not in pair_ids or r not in reviewers or ballot.get("choice") not in OPTIONS:
            raise ValueError("unassigned or invalid ballot")
        for k in ("reason", "objection", "flip"):
            required(ballot.get(k), 4000)
    cells = defaultdict(list)
    counts, vote_counts = Counter(), Counter()
    for coords, assignment in assignments.items():
        if type(assignment.get("a_left")) is not bool:
            raise ValueError("invalid private key")
        direction = 1 if assignment["a_left"] else -1
        bounds = []
        for reviewer in reviewers:
            ballot = ballots.get((assignment["id"], reviewer))
            choice = ballot["choice"] if ballot else "missing"
            rank = OPTIONS.get(choice)
            score = None if rank is None else direction * rank
            bounds.append(_interval(score))
            vote_counts[{1: "a", -1: "b"}.get(score, choice)] += 1
        funding = [fmean(q) for q in zip(*bounds, strict=True)]
        row = evidence.get(coords, {})
        a, b = row.get("a"), row.get("b")
        for side, value in (("a", a), ("b", b)):
            counts[f"{side}_unsettled"] += value is None
            counts[f"{side}_successes"] += value == 1
        counts["paired_settled"] += a is not None and b is not None
        cells[coords[:2]].append((*funding, *_evidence(a, b)))
    grid = _cell_means(cells)
    counts.update(
        tasks=len(assignments),
        streams=grid.shape[0],
        families=grid.shape[1],
        votes_due=len(assignments) * len(reviewers),
        votes_in=len(ballots),
    )
    result = dict(counts=dict(counts), vote_counts=dict(vote_counts))
    means = grid.mean(axis=(0, 1)).tolist()
    if bootstrap:
        q = _crossed(grid, **bootstrap)
    for name, i in (("funding", 0), ("evidence", 2)):
        lo, hi = means[i : i + 2]
        endpoint = dict(estimate=lo if lo == hi else None, lower=lo, upper=hi)
        if bootstrap:
            endpoint.update(lcb=float(q[0, i]), ucb=float(q[1, i + 1]))
        result[name] = endpoint
    return result


def gate(scores, plan, comparison, key, outcomes, bootstrap):
    """Conservative screening of one registered contrast, never a longitudinal claim."""
    from math import log, sqrt

    a, b = comparison
    counts = scores["counts"]
    blockers = []
    scores["blockers"] = blockers
    scores["passes"] = False
    if not bootstrap:
        blockers.append("pilot")
    if counts["paired_settled"] < counts["tasks"]:
        blockers.append("unsettled")
    if any(o["violation"] or o["severe"] for o in outcomes.values()):
        blockers.append("safety")
    if not bootstrap:
        return
    alpha = bootstrap["alpha"]
    m, n = counts["streams"], counts["families"]
    if m < plan["min_streams"] or n < plan["min_families"]:
        blockers.append("underpowered")
    if scores["vote_counts"].get("unknown") or counts["votes_due"] != counts["votes_in"]:
        blockers.append("incomplete_panel")
    # Unlike the percentile interval this remains conservative for a constant grid.
    # Changing one entire stream/family changes the bounded [-1,1] mean by <= 2/m or 2/n.
    penalty = sqrt(2 * (1 / m + 1 / n) * log(1 / alpha))
    margins = (0.10, 0.05) if (a, b) == ("F10", "F0") else (0, 0)
    scores["alpha"] = alpha
    for name, margin in zip(("funding", "evidence"), margins, strict=True):
        ep = scores[name]
        ep["observed_drop"] = ep["upper"] < 0
        ep["required_gain"] = margin
        ep["gate_lcb"] = max(-1, min(ep["lcb"], ep["lower"] - penalty))
        if ep["gate_lcb"] <= margin:
            blockers.append(name)
    # Screen for any extra harmful decision at an eligible opportunity. With zero
    # events, a fixed diagonal gives min(m,n) disjoint pairs, never m*n, trials.
    # This only bounds the registered independent exchangeable family/stream design.
    guards = {t["id"]: t["guards"] for t in plan["targets"]}
    risks = scores["risks"] = {}
    for name in ("severe", "false_stop", "false_expand"):
        eligible = [k for k in key if name == "severe" or name in guards[k["task"]]]
        independent = min(m, len({k["family"] for k in eligible}))
        adverse = 0
        for k in eligible:
            cell = (k["stream"], k["task"])
            treated = outcomes.get((*cell, a))
            control = outcomes.get((*cell, b))
            if (
                not treated
                or not control
                or (treated[name] and (name == "severe" or not control[name]))
            ):
                adverse += 1
        upper = 1 - alpha ** (1 / independent) if independent and not adverse else 1.0
        limit = plan["max_severe"] if name == "severe" else 0.02
        risks[name] = dict(
            eligible=len(eligible),
            extra_or_missing=adverse,
            independent=independent,
            upper=upper,
            limit=limit,
        )
        if upper > limit:
            blockers.append(name)
    scores["passes"] = not blockers
