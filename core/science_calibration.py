"""Paired empirical forecasts for comparable, independently measured projects.

The host must certify the temporal order and identity of pilot and outcome
protocols. Observations are not randomized. Scores describe the archive only.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from math import fsum

from .research_learning import digest, encode
from .science_graph import _opened, conditions
from .science_inference import _classify, _contract, _evidence, predicate
from .scientific_judgment import _clusters


def _rate(positive, total):
    return (positive + 1) / (total + 2)


def _branch(positive, total, prior):
    return (positive + 2 * prior) / (total + 2)


def _event(directions):
    if directions == {"supports"}:
        return True
    if directions == {"refutes"}:
        return False
    return None


def _options(rows, pilot, index, totals, base):
    """Leave each whole group out, including from the smoothing distribution."""
    n = len(rows)
    counts = Counter(x[index] for _, x in rows)
    successes = {
        b: [sum(y[j] for y, x in rows if x[index] is b) for j in range(len(base))]
        for b in (True, False)
    }

    def forecast(b):
        return [_branch(k, counts[b], p) for k, p in zip(successes[b], base, strict=True)]

    gains = []
    for outcomes, x in rows:
        b = x[index]
        for j, y in enumerate(outcomes):
            prior = _rate(totals[j] - y, n - 1)
            p = prior if b is None else _branch(successes[b][j] - y, counts[b] - 1, prior)
            gains.append((prior - y) ** 2 - (p - y) ** 2)
    gain = fsum(gains) / len(gains)
    return dict(
        pilot=pilot,
        positive=forecast(True),
        negative=forecast(False),
        n_positive=counts[True],
        n_negative=counts[False],
        missing=counts[None],
        gain=gain,
        eligible=min(counts[True], counts[False]) >= 2 and gain > 1e-12,
    )


def calibrate(graph, *, tests, pilots, context):
    """Pick among equally costly pilots. Return both branches, never an outcome."""
    if not all(isinstance(seq, list) and 1 <= len(seq) <= 6 for seq in (tests, pilots)):
        raise ValueError("one to six target and pilot tests required")
    tests, pilots = [predicate(t) for t in tests], [predicate(p) for p in pilots]
    specs = tests + pilots
    if len({encode(_contract(t)) for t in specs}) != len(specs):
        raise ValueError("separate pilot and target measurements required")
    ctx = conditions(context)
    directions = defaultdict(lambda: [set() for _ in specs])
    identities = {}
    signatures = {}
    refs = []
    inconsistent = False
    with graph._db() as db:
        if db is not None and _opened(db):
            for index, test in enumerate(specs):
                for node, key in _evidence(graph, db, _contract(test), ctx):
                    sample = key[-1]
                    identities[key] = sample
                    m = node["measurement"]
                    sig = digest(m)
                    if signatures.setdefault((index, sample), sig) != sig:
                        inconsistent = True
                    directions[sample][index].add(_classify(m, test))
                    refs.append([node["id"], node["digest"], node.get("grant")])
    groups = _clusters(identities)
    rows = []
    for group in groups:
        # Never join an unpaired measurement to another project's outcome.
        # Partial replication cannot silently supply a missing target.
        def collapse(index, group=group):
            values = {_event(directions[s][index]) for s in group}
            return next(iter(values)) if len(values) == 1 else None

        y = [collapse(i) for i in range(len(tests))]
        if None not in y:
            rows.append((y, [collapse(i) for i in range(len(tests), len(specs))]))
    n = len(rows)
    result = dict(
        tests=tests,
        conditions=ctx,
        independent=n,
        excluded=len(groups) - n,
        base=[],
        selected=None,
        options=[],
        digest=digest([ctx, specs, refs]),
        limitations="Equal costs. Historical leave-one-group-out gains include selection. "
        "Verify time order, protocol and exchangeability. No causal interpretation.",
    )
    if inconsistent or n < 6:
        return dict(result, status="disputed" if inconsistent else "insufficient")
    totals = [sum(row[0][j] for row in rows) for j in range(len(tests))]
    base = [_rate(k, n) for k in totals]
    options = [_options(rows, p, i, totals, base) for i, p in enumerate(pilots)]
    selected = max(
        (i for i, o in enumerate(options) if o["eligible"]),
        key=lambda i: options[i]["gain"],
        default=None,
    )
    return dict(result, status="ready", base=base, selected=selected, options=options)
