"""Falsifiable comparisons and problem discovery. No text-derived truth or votes."""

from __future__ import annotations

import json
import math
import operator
import time
from collections import Counter, defaultdict
from statistics import fmean

from .research_learning import digest, encode, required
from .science_graph import _id, _opened, _text, conditions, norm, words

_OPS = {"gt": operator.gt, "lt": operator.lt, "le": operator.le, "ge": operator.ge}


def _number(x):
    if type(x) not in (float, int) or not -1e100 <= x <= 1e100:
        raise ValueError("invalid measurement")
    return float(x)


def predicate(raw):
    """A narrow, fully specified test. The surrounding prose is never certified."""
    if (
        not isinstance(raw, dict)
        or set(raw) != {"protocol", "metric", "unit", "relation", "threshold"}
        or raw["relation"] not in _OPS
    ):
        raise ValueError("invalid empirical predicate")
    return dict(
        protocol=_text(raw["protocol"], 100),
        metric=_text(raw["metric"], 80),
        unit=_text(raw["unit"], 40),
        relation=raw["relation"],
        threshold=_number(raw["threshold"]),
    )


def _contract(data):
    return {k: data[k] for k in ("protocol", "metric", "unit")}


def _numbers(data):
    if not isinstance(data, dict) or not data or len(data) > 36:
        raise ValueError("nonempty measurement set required")
    result = {}
    for field, row in data.items():
        if (
            _text(field, 80) != field
            or not isinstance(row, dict)
            or set(row) - {"estimate", "n", "uncertainty"}
            or not {"estimate", "n"} <= row.keys()
            or type(row["n"]) is not int
            or not 1 <= row["n"] < 2**53
        ):
            raise ValueError("invalid evidence fields")
        uncertainty = _number(row.get("uncertainty", 0.0))
        if uncertainty < 0:
            raise ValueError("negative uncertainty")
        result[field] = dict(n=row["n"], estimate=_number(row["estimate"]), uncertainty=uncertainty)
    return result


def attest(
    graph,
    *,
    protocol,
    unit,
    context,
    lineage,
    sample,
    measure,
    reference,
    expected=None,
    reason=None,
    notify=True,
):
    """Host-only, atomic comparison of two bounded computations on a pinned sample.

    The host authenticates provenance, distinct implementations and unit conventions.
    Each sample gets a stable per-metric head and one immutable evidence receipt.
    """
    graph._writable()
    if not callable(measure) or not callable(reference) or measure is reference:
        raise ValueError("two independent implementations required")
    protocol, unit = _text(protocol, 100), _text(unit, 40)
    lineage = digest(required(lineage, 256))
    sample = _id(sample)
    context = conditions(context)
    from .scientific_questions import unknown

    if unknown(context):
        raise ValueError("explicit scope required")
    started = time.time_ns()
    primary = _numbers(measure())
    control = _numbers(reference())
    if primary.keys() != control.keys() or any(
        primary[m]["n"] != c["n"]
        or primary[m]["uncertainty"] != c["uncertainty"]
        or not math.isclose(primary[m]["estimate"], c["estimate"], rel_tol=1e-10, abs_tol=1e-12)
        for m, c in control.items()
    ):
        raise ValueError("independent measurement disagreement")
    # Even numerically close computations may straddle a scientific threshold.
    # Keep their full envelope so neither ordering can settle such a comparison.
    for metric, row in control.items():
        gap = abs(row["estimate"] - primary[metric]["estimate"])
        if gap:
            row["uncertainty"] = math.nextafter(row["uncertainty"] + gap, math.inf)
    if expected is not None and (
        not isinstance(expected, dict)
        or expected.keys() != control.keys()
        or not required(reason, 400)
    ):
        raise ValueError("correction requires all prior digests and a reason")
    project = digest([graph.book.tenant, graph.book.project])
    proof = dict(
        project=project,
        lineage=lineage,
        sample=sample,
        output=digest([primary, control]),
        reason=reason,
    )
    result = []
    with graph._db(True) as db:
        for metric, row in sorted(control.items()):
            contract = dict(protocol=protocol, metric=metric, unit=unit)
            anchor = digest([contract, context, lineage, sample])
            obj = graph._identity("host", anchor)
            old = db.execute("SELECT * FROM science_heads WHERE id=?", (obj,)).fetchone()
            doc = dict(
                kind="evidence",
                title=f"{protocol} {metric}"[:160],
                statement=f"{metric} = {row['estimate']:.10g} {unit} (n={row['n']})",
                conditions=context,
                measurement=dict(**contract, **row),
                links=[],
                aliases=[metric, protocol],
                assumptions=[],
            )
            if expected is not None:
                if not old or old["hash"] != expected[metric] or old["retired"]:
                    raise ValueError("stale correction")
            elif old:
                body = json.loads(old["body"])
                if old["retired"] or body["measurement"] != doc["measurement"]:
                    raise ValueError("correction requires current digest")
                result.append(dict(graph._read(db, obj), changed=False))
                continue
            # A correction or a new grant cannot turn an old assay into a prospective test.
            first = json.loads(old["body"])["_private"].get("first_measurement") if old else started
            key, changed = graph._save(
                db, "host", anchor, doc, private=dict(proof, first_measurement=first)
            )
            result.append(dict(graph._read(db, key), changed=changed))
    if notify:
        for node in result:
            if node["changed"]:
                graph._notify(node)
    return result


def _evidence(graph, db, contract, context, *, after=None):
    rows = db.execute(
        """SELECT h.id,h.body FROM science_heads h
        LEFT JOIN science_grants g ON g.id=h.id AND g.recipient=? AND h.hash=g.hash
        WHERE h.retired=0 AND h.origin='host' AND (h.owner=? OR g.id IS NOT NULL)
        AND json_extract(h.body,'$.measurement.protocol')=?
        AND json_extract(h.body,'$.measurement.metric')=?
        AND json_extract(h.body,'$.measurement.unit')=?
        AND json_extract(h.body,'$.conditions')=? ORDER BY h.id""",
        (
            graph.owner,
            graph.owner,
            contract["protocol"],
            contract["metric"],
            contract["unit"],
            encode(context),
        ),
    )
    for row in rows:
        node = graph._read(db, row["id"])
        if node is None:
            continue
        m = node["measurement"]
        if _contract(m) != contract or encode(node["conditions"]) != encode(context):
            raise ValueError("inconsistent scope")
        proof = json.loads(row["body"])["_private"]
        if after is not None:
            node["preexisting"] = (proof.get("first_measurement") or 0) <= after
        yield node, tuple(proof[k] for k in ("project", "lineage", "sample"))


def _classify(m, test):
    center, width = m["estimate"], m["uncertainty"]
    outcomes = {
        _OPS[test["relation"]](v, test["threshold"]) for v in (center - width, center + width)
    }
    if len(outcomes) > 1:
        return "unclear"
    return "supports" if True in outcomes else "refutes"


def evaluate(graph, test, context, *, db=None):
    """Collapse connected projects/samples, keep disagreements before display limits."""
    test = predicate(test)
    conditions(context)
    if db is None:
        with graph._db() as opened:
            if opened is None or not _opened(opened):
                return _summary([], test, context)
            return evaluate(graph, test, context, db=opened)
    matches = list(_evidence(graph, db, _contract(test), context))
    return _summary(matches, test, context)


def _summary(matches, test, context):
    from .scientific_judgment import _clusters

    grouped = defaultdict(list)
    signatures = defaultdict(set)
    refs = []
    readings = {}
    values = defaultdict(set)
    sample_directions = defaultdict(set)
    for node, key in matches:
        measurement = node["measurement"]
        direction = _classify(measurement, test)
        grouped[key].append(direction)
        signatures[key[-1]].add(digest(measurement))
        values[key[-1]].add(measurement["estimate"])
        sample_directions[key[-1]].add(direction)
        readings[node["id"]] = dict(
            local=node["local"],
            estimate=measurement["estimate"],
            n=measurement["n"],
            uncertainty=measurement["uncertainty"],
        )
        refs.append(
            dict(id=node["id"], digest=node["digest"], direction=direction, grant=node.get("grant"))
        )
    # Same sample under several labels cannot yield several votes.
    components = _clusters({key: key[-1] for key in grouped})
    disputed = any(len(v) > 1 for v in signatures.values())
    counts = Counter()
    for samples in components:
        directions = set().union(*(sample_directions[s] for s in samples))
        if {"supports", "refutes"} <= directions:
            counts["mixed"] += 1
        elif directions == {"supports"} or directions == {"refutes"}:
            counts[next(iter(directions))] += 1
        else:
            counts["unclear"] += 1
    if disputed:
        status = "disputed"
    elif counts["mixed"] or (counts["supports"] and counts["refutes"]):
        status = "conflict"
    elif counts["refutes"]:
        status = "counterevidence"
    elif counts["supports"]:
        status = "conditional"
    elif matches:
        status = "unclear"
    else:
        status = "untested"
    refs.sort(key=lambda r: (r["direction"] != "refutes", r["id"]))
    return dict(
        status=status,
        conditions=context,
        predicate=test,
        independent=len(components),
        observations=len(values),
        supports=counts["supports"],
        refutes=counts["refutes"],
        mixed=counts["mixed"],
        unclear=counts["unclear"],
        range=[min(min(v) for v in values.values()), max(max(v) for v in values.values())]
        if values
        else None,
        mean=fmean(
            sorted(fmean(sorted(next(iter(values[s])) for s in samples)) for samples in components)
        )
        if components and not disputed
        else None,
        evidence=[dict(r, **readings[r["id"]]) for r in refs[:5]],
        more_evidence=max(0, len(refs) - 5),
        digest=digest([test, context, refs]),
        interpretation="Tests only this numerical predicate. No causal or universal inference.",
    )


def brief(node):
    return {
        k: node[k]
        for k in ("id", "kind", "title", "revision", "digest", "status", "origin", "local")
        if k in node
    }


def inspect(graph, key):
    with graph._db() as db:
        if db is None:
            return None
        if not _opened(db):
            node = graph.get(key)
            return (
                dict(node=node, relations=[], unavailable=0, use="scoped_measurement")
                if node
                else None
            )
        item = graph._read(db, key)
        if not item:
            return None
        neighbors = []
        missing = 0
        if item["local"]:
            for edge in item["links"]:
                end = graph._read(db, edge["target"])
                if end:
                    neighbors.append(dict(brief(end), relation=edge["relation"], incoming=False))
                else:
                    missing += 1
        refs = db.execute(
            """SELECT e.src,e.relation FROM science_edges e
            JOIN science_heads h ON h.id=e.src AND h.owner=? AND h.retired=0
            WHERE e.dst=? ORDER BY h.stamp DESC""",
            (graph.owner, key),
        )
        for row in refs:
            other = graph._read(db, row["src"])
            if other:
                neighbors.append(dict(brief(other), relation=row["relation"], incoming=True))
            if len(neighbors) >= 12:
                break
        result = dict(
            node=item,
            relations=neighbors,
            unavailable=missing,
            use="review_only" if item["kind"] != "evidence" else "scoped_measurement",
        )
        if item["origin"] == "finding":
            result["use"] = "scoped_case"
        if item["origin"] == "projection":
            result["source_use"] = item["use"]
        if item["origin"] == "observation":
            result["recall"] = dict(topic=item["topic"], conditions=item["conditions"])
        if item.get("predicate"):
            result["check"] = evaluate(graph, item["predicate"], item["conditions"], db=db)
    if item["kind"] == "method":
        from .science_curator import skills

        result["skills"] = skills(graph.state, item)
    return result


def compatible(a, b):
    return all(encode(a[k]) == encode(b[k]) for k in a.keys() & b.keys())


def _revived(graph, db):
    """Follow new capabilities and new measurements back to older open questions."""
    linked = {}
    rows = db.execute(
        """SELECT DISTINCT dst FROM science_edges e JOIN science_heads h ON h.id=e.src
        WHERE h.owner=? AND h.retired=0 AND h.kind IN ('model','method')
        AND e.relation IN ('tests','addresses') ORDER BY h.stamp DESC""",
        (graph.owner,),
    )
    for row in rows:
        problem = graph._read(db, row["dst"])
        if problem and problem["kind"] == "problem":
            linked[problem["id"]] = problem
        if len(linked) >= 16:
            break
    for method in graph._search(db, "", "method", 8):
        for term in [method["title"], *method["aliases"][:2]]:
            for item in graph._search(db, term, "problem", 4):
                linked[item["id"]] = item
    for obs in graph._search(db, "", "evidence", 16):
        if obs["origin"] != "host":
            continue
        m = obs["measurement"]
        matches = db.execute(
            """SELECT id FROM science_heads WHERE retired=0 AND owner=?
            AND json_extract(body,'$.predicate.protocol')=?
            AND json_extract(body,'$.predicate.metric')=?
            AND json_extract(body,'$.predicate.unit')=?
            AND json_extract(body,'$.conditions')=? ORDER BY stamp DESC""",
            (graph.owner, m["protocol"], m["metric"], m["unit"], encode(obs["conditions"])),
        )
        for row in matches:
            if item := graph._read(db, row["id"]):
                linked[item["id"]] = item
                if len(linked) >= 128:
                    return list(linked.values())
    return list(linked.values())


def frontier(graph, query="", limit=5):
    """Look for refutations and ways to test dormant questions. Never auto-resolve."""
    if (
        type(limit) is not int
        or not 1 <= limit <= 12
        or not isinstance(query, str)
        or len(query) > 512
    ):
        raise ValueError("invalid frontier query")
    with graph._db() as db:
        if db is None or not _opened(db):
            return []
        problems = [] if query.strip() else _revived(graph, db)
        problems.extend(graph._search(db, query, "problem", 60))
        for kind in ("claim", "model"):
            problems.extend(graph._search(db, query, kind, 40))
        suggestions = []
        for idea in {n["id"]: n for n in problems}.values():
            obj = brief(idea)
            links = []
            if idea.get("use") == "counterevidence":
                obj.update(reason="counterexample", test=idea.get("test"), use="counterevidence")
                suggestions.append((0, obj))
                continue
            if idea.get("predicate"):
                check = evaluate(graph, idea["predicate"], idea["conditions"], db=db)
                obj["check"] = check
                if check["status"] in ("conflict", "counterevidence", "disputed"):
                    obj.update(
                        reason="counterexample", test=idea.get("falsifier") or idea.get("test")
                    )
                    suggestions.append((0, obj))
                    continue
            if idea["kind"] != "problem":
                continue
            for edge in db.execute(
                "SELECT src,relation FROM science_edges WHERE dst=?", (idea["id"],)
            ):
                if edge["relation"] not in ("addresses", "tests"):
                    continue
                node = graph._read(db, edge["src"])
                if (
                    node
                    and node["kind"] in ("model", "method")
                    and compatible(idea["conditions"], node["conditions"])
                ):
                    links.append(brief(node))
                if len(links) >= 3:
                    break
            if not links:
                match_text = " ".join([idea["title"], idea.get("test", ""), idea["statement"]])[
                    :512
                ]
                for method in graph._search(db, match_text, "method", 6):
                    if not compatible(idea["conditions"], method["conditions"]):
                        continue
                    labels = [norm(method["title"]), *[norm(a) for a in method["aliases"]]]
                    text = norm(
                        idea["title"] + " " + idea.get("test", "") + " " + idea["statement"]
                    )
                    if (
                        any(len(s) > 2 and s in text for s in labels)
                        or len(words(text) & words(" ".join(labels))) >= 2
                    ):
                        links.append(brief(method))
            obj.update(
                test=idea.get("test"),
                reason="possible_test" if links else "open",
                leads=links[:3],
                use="review_only",
            )
            suggestions.append((1 if links else 2, obj))
        suggestions.sort(key=lambda x: x[0])
        return [entry for _, entry in suggestions[:limit]]


def probes(items):
    """The event definition, units, time horizon and cost key must match exactly."""
    if not isinstance(items, list) or not 1 <= len(items) <= 12:
        raise ValueError("expected one to twelve probes")
    result = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"event", "probability", "cost"}:
            raise ValueError("expected event, probability and cost")
        name = _text(item["event"], 160)
        cost, p = _number(item["cost"]), _number(item["probability"])
        if not 1e-10 <= cost <= 1e10 or not 0 <= p <= 1 or name in result:
            raise ValueError("invalid or duplicated probe")
        result[name] = dict(probability=p, cost=cost)
    return result


def _entropy(p):
    return -math.fsum(x * math.log2(x) for x in (p, 1 - p) if x > 0)


def distinguish(graph, ids, budget):
    """One prospective observation. Equal priors are explicit, not estimated from votes."""
    if (
        not isinstance(ids, list)
        or not 2 <= len(ids) <= 8
        or len({_id(i) for i in ids}) != len(ids)
        or _number(budget) <= 0
    ):
        raise ValueError("distinct models and a positive budget required")
    with graph._db() as db:
        if db is None or not _opened(db):
            raise ValueError("missing models")
        models = [graph._read(db, i) for i in ids]
        if any(not m or m["kind"] != "model" or not m.get("probes") for m in models):
            raise ValueError("live models with predictions required")
        from .scientific_questions import unknown

        if unknown(models[0]["conditions"]) or len({encode(m["conditions"]) for m in models}) != 1:
            raise ValueError("incompatible model scopes")
        common = set.intersection(*(set(m["probes"]) for m in models))
        options = []
        for event in sorted(common):
            forecasts = [m["probes"][event] for m in models]
            costs = {f["cost"] for f in forecasts}
            if len(costs) != 1:
                raise ValueError("inconsistent probe costs")
            cost = costs.pop()
            if cost > budget:
                continue
            ps = [f["probability"] for f in forecasts]
            gain = _entropy(fmean(ps)) - fmean(map(_entropy, ps))
            if gain > 1e-12:
                options.append(
                    dict(
                        event=event,
                        cost=cost,
                        probabilities=ps,
                        information_bits=gain,
                        bits_per_cost=gain / cost,
                    )
                )
        options.sort(key=lambda x: (-x["bits_per_cost"], -x["information_bits"], x["event"]))
        return dict(
            models=[brief(m) for m in models],
            options=options,
            assumptions=(
                "Equal model weights. Estimates are hypotheses. "
                "Confirm identical event, units, horizon and cost scale before use."
            ),
            event_identity_verified=False,
            action="consider_test" if options else "need_distinct_feasible_predictions",
        )


def synthesis_live(graph, db, context, pins, *, observe=None):
    for pin in pins:
        result = evaluate(graph, pin["predicate"], context, db=db)
        if result["digest"] != pin["digest"]:
            return False
        if observe is not None:
            observe(result)
    return True


def synthesize(graph, *, title, tests, context):
    """Materialise an exact scoped digest for independent review. Automatically expires.

    No model writes measurement values. Each digest covers the complete pre-limit
    evidence set including counterexamples and the identities of all grants.
    """
    if not isinstance(tests, list) or not 1 <= len(tests) <= 5:
        raise ValueError("one to five predicates required")
    tests = sorted([predicate(t) for t in tests], key=encode)
    if len({encode(t) for t in tests}) != len(tests):
        raise ValueError("duplicate predicate")
    scope = conditions(context)
    title = _text(title, 160)
    with graph._db(True) as db:
        snapshots = [evaluate(graph, test, scope, db=db) for test in tests]
        if not any(s["independent"] for s in snapshots):
            raise ValueError("no live observations")
        pins = [dict(predicate=s["predicate"], digest=s["digest"]) for s in snapshots]
        results = [
            dict(
                test=s["predicate"],
                **{
                    k: s[k]
                    for k in (
                        "status",
                        "independent",
                        "supports",
                        "refutes",
                        "mixed",
                        "unclear",
                        "range",
                        "mean",
                    )
                },
            )
            for s in snapshots
        ]
        line = " ".join(
            f"{s['test']['metric']} {s['test']['relation']} {s['test']['threshold']} "
            f"{s['test']['unit']} ({s['test']['protocol']}): {s['supports']} support, "
            f"{s['refutes']} refute, {s['mixed']} mixed, {s['unclear']} unresolved; {s['status']}."
            for s in results
        )
        if len(line) > 1200:
            raise ValueError("use fewer tests or shorter metric names")
        doc = dict(
            kind="claim",
            title=title,
            statement=line,
            conditions=scope,
            results=results,
            test="Replicate on a new independent source.",
            falsifier="A contrary result challenges a generalization. Inspect exceptions.",
            aliases=[],
            assumptions=[],
            links=[],
        )
        obj, changed = graph._save(
            db, "synthesis", digest([scope, tests]), doc, private=dict(pins=pins)
        )
        node = graph._read(db, obj)
        if not node:
            raise ValueError("evidence changed")
    if changed:
        graph._notify(node)
    return dict(node, changed=changed)
