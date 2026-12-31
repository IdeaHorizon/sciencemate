"""Prospective check of a single frozen diagnostic, without updating it on the test set.

Host only for registration. Every read recomputes the paired evidence and
refuses to reuse a forecast after losing the original authority.
"""

from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from statistics import fmean

from .research_learning import digest, encode
from .science_calibration import _event, calibrate
from .science_graph import _opened, conditions
from .science_inference import _classify, _contract, _evidence, predicate
from .scientific_judgment import _clusters

_SCHEMA = """CREATE TABLE IF NOT EXISTS science_training (
 plan TEXT NOT NULL, receipt TEXT NOT NULL, PRIMARY KEY(plan,receipt))"""


def _spec(graph, tests, pilots, context):
    if not all(isinstance(t, list) and 1 <= len(t) <= 6 for t in (tests, pilots)):
        raise ValueError("one to six tests and pilots required")
    target = [predicate(t) for t in tests]
    probes = [predicate(p) for p in pilots]
    if len({encode(_contract(t)) for t in target + probes}) != len(target) + len(probes):
        raise ValueError("duplicate endpoint")
    key = digest(["forecast-1", graph.owner, sorted(target, key=encode), conditions(context)])
    return key, target, probes


def _data(graph, db, specs, context, *, after=None):
    for j, spec in enumerate(specs):
        for node, identity in _evidence(graph, db, _contract(spec), context, after=after):
            yield (
                [node["id"], node["digest"], node.get("grant")],
                j,
                identity,
                node["measurement"],
                node.get("preexisting"),
            )


def _plan(graph, db, key):
    rec = db.execute(
        "SELECT body FROM events WHERE scope=? AND kind='science_validation' AND id=?",
        (graph.book.scope, key),
    ).fetchone()
    if not rec:
        return None
    entry = json.loads(rec[0])
    if entry["hash"] != digest([key, entry["model"]]):
        raise ValueError("damaged forecast commitment")
    return entry


def freeze(graph, *, tests, pilots, context):
    """One durable selection per actor, target set and context. No retrospective refit."""
    key, tests, pilots = _spec(graph, tests, pilots, context)
    with graph._db(True) as db:
        db.execute(_SCHEMA)
        previous = _plan(graph, db, key)
        if previous:
            if previous["model"]["spec"] != digest([tests, pilots]):
                raise ValueError("selection already registered")
            return previous["hash"]
        result = calibrate(graph, tests=tests, pilots=pilots, context=context)
        if result["status"] != "ready":
            raise ValueError("insufficient or disputed archive")
        refs = [r for r, *_ in _data(graph, db, tests + pilots, context)]
        if digest([context, tests + pilots, refs]) != result["digest"]:
            raise ValueError("archive changed")
        selected = result["selected"]
        branch = result["options"][selected] if selected is not None else None
        pins = sorted(digest(r) for r in refs)
        model = dict(
            frozen_at=time.time_ns(),
            spec=digest([tests, pilots]),
            base=result["base"],
            selected=selected,
            positive=branch["positive"] if branch else None,
            negative=branch["negative"] if branch else None,
            pins=digest(pins),
        )
        checksum = digest([key, model])
        graph.book._append(db, "science_validation", key, dict(hash=checksum, model=model))
        db.executemany("INSERT INTO science_training VALUES (?,?)", [(key, pin) for pin in pins])
        return checksum


def _blocked(status):
    return dict(status=status, n=0, gain=None, selected=None)


def followup(graph, *, tests, pilots, context):
    """Re-score on disjoint live components, with the original baseline and selected pilot."""
    key, tests, pilots = _spec(graph, tests, pilots, context)
    specs = tests + pilots
    with graph._db() as db:
        if db is None or not _opened(db):
            return None
        entry = _plan(graph, db, key)
        if not entry:
            return None
        model = entry["model"]
        if model["spec"] != digest([tests, pilots]):
            return _blocked("inconclusive")
        pins = {
            row[0]
            for row in db.execute("SELECT receipt FROM science_training WHERE plan=?", (key,))
        }
        if digest(sorted(pins)) != model["pins"]:
            return _blocked("stale")
        if not model.get("frozen_at"):
            return _blocked("stale")
        groups = {}
        train = set()
        directions = defaultdict(lambda: [set() for _ in specs])
        seen = {}
        for ref, j, identity, m, old in _data(graph, db, specs, context, after=model["frozen_at"]):
            sample = identity[-1]
            sig = digest(m)
            if seen.setdefault((sample, j), sig) != sig:
                return _blocked("stale")
            groups[identity] = sample
            pin = digest(ref)
            if old or pin in pins:
                train.add(sample)
            if pin in pins:
                pins.remove(pin)
            directions[sample][j].add(_classify(m, specs[j]))
        if pins:
            return _blocked("stale")
    selected = model["selected"]
    scores = []
    omitted = 0
    counts = Counter()
    for group in _clusters(groups):
        if train.intersection(group):
            continue

        def event(j, group=group):
            values = {_event(directions[s][j]) for s in group}
            return next(iter(values)) if len(values) == 1 else None

        y = [event(j) for j in range(len(tests))]
        if None in y:
            omitted += 1
            continue
        outcome = event(len(tests) + selected) if selected is not None else None
        counts[outcome] += 1
        base = model["base"]
        estimate = base if outcome is None else model["positive" if outcome else "negative"]
        scores.append(
            fmean((b - v) ** 2 - (p - v) ** 2 for b, p, v in zip(base, estimate, y, strict=True))
        )
    n = len(scores)
    gain = fmean(scores) if scores and selected is not None else None
    if selected is None:
        status = "inconclusive"
    elif n and gain < -1e-12:
        status = "adverse"
    elif n < 6:
        status = "waiting"
    elif min(counts[True], counts[False]) >= 2 and n * gain - max(scores) > 1e-12 and not omitted:
        status = "supported"
    else:
        status = "inconclusive"
    return dict(
        status=status,
        n=n,
        excluded=omitted,
        missing=counts[None],
        gain=gain,
        selected=selected,
        helped=sum(g > 1e-12 for g in scores),
        harmed=sum(g < -1e-12 for g in scores),
        commitment=entry["hash"],
    )
