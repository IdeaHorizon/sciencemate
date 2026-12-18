"""Finite conjecture lab. The host alone calls build and confirm.

Discovery and confirmation use different orders. A violation is a concrete
counterexample to a claim over that class. Passing an enumeration only checks
the stated finite population. No candidate code is executed.
"""

from __future__ import annotations

import json
from collections import Counter
from functools import lru_cache
from hashlib import sha256
from itertools import combinations, permutations
from math import factorial
from pathlib import Path

_MANIFEST = "02ffb9b67f998b8817c25aa85e9ff14b9705270300b24d5f4cd09463868d1f60"
_GRAPH = ("graph_trees", "graph_even_cycles", "graph_odd_cycles")
_PERM = ("permutation_involutions", "permutation_derangements", "permutation_remaining")
_ORDER = [s for pair in zip(_GRAPH, _PERM, strict=True) for s in pair]
_CLASSES = dict(
    zip(
        _ORDER,
        (
            "trees",
            "involutions (including identity)",
            "bipartite graphs containing at least one cycle",
            "derangements that are not involutions",
            "graphs containing an odd cycle",
            "non-involutions with at least one fixed point",
        ),
        strict=True,
    )
)
_GRAPH_FEATURES = (
    "n",
    "edges",
    "diameter",
    "max_degree",
    "matching",
    "domination",
    "clique",
    "independence",
)
_PERM_FEATURES = ("n", "descents", "inversions", "cycles", "lis", "lds", "max_shift", "excedances")
_METHOD = (
    "Exact integer margins in this finite class. Build checks each invariant with two "
    "implementations. An independent checker replays witnesses and extremal slack. "
    "Neither completeness of the atlas nor inference to larger orders is certified."
)


def _encode(obj):
    return json.dumps(obj, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def _features(case_id):
    if not isinstance(case_id, str) or case_id not in _ORDER:
        raise ValueError("unknown discrete case")
    return _GRAPH_FEATURES if case_id in _GRAPH else _PERM_FEATURES


def _prompt(case_id):
    graph = case_id in _GRAPH
    objects = (
        "simple connected undirected graphs (one representative per Graph Atlas entry)"
        if graph
        else "permutations of 1..n in one-line notation"
    )
    glossary = (
        "n vertices, edges count, diameter in hops, max_degree, maximum matching "
        "size (edges), minimum domination size (closed neighborhoods), maximum clique "
        "and independence sizes. Vertex labels start at zero."
        if graph
        else "n positions, descents count adjacent drops, inversions count all inverted pairs, "
        "cycles includes singletons, lis and lds are longest strictly increasing and "
        "decreasing subsequence lengths, max_shift is maximum absolute displacement, "
        "excedances count p(i)>i."
    )
    anchor = (
        [("domination", 2), ("diameter", -1)]
        if graph
        else [("descents", 2), ("cycles", 1), ("n", -1)]
    )
    schema = dict(
        type="object",
        additionalProperties=False,
        required=["terms", "offset"],
        description="Test sum(weight * feature) + offset >= 0. Distinct features; "
        "use both signs. Seek a sharp nonidentity or a useful counterexample.",
        properties=dict(
            terms=dict(
                type="array",
                minItems=2,
                maxItems=4,
                items=dict(
                    type="object",
                    additionalProperties=False,
                    required=["feature", "weight"],
                    properties=dict(
                        feature=dict(type="string", enum=list(_features(case_id))),
                        weight=dict(type="integer", enum=[-4, -3, -2, -1, 1, 2, 3, 4]),
                    ),
                ),
            ),
            offset=dict(type="integer", minimum=-8, maximum=8),
        ),
    )
    return dict(
        id=case_id,
        domain="graph_theory" if graph else "combinatorics",
        lineage="finite-v1-" + case_id,
        brief=(
            f"Investigate {_CLASSES[case_id]} among {objects}. "
            f"{glossary} Discover and stress-test a structural bound of your choice. "
            "Explore n=4..6. A separate exhaustive n=7 check follows. "
            "A counterexample refutes a general bound; finite agreement cannot prove one. "
            "Test sum(weight*feature)+offset>=0 with 2-4 distinct features, both signs."
        ),
        schema=schema,
        anchor=dict(terms=[dict(feature=f, weight=w) for f, w in anchor], offset=0 if graph else 1),
    )


def _linear(case_id, spec):
    features = _features(case_id)
    if not isinstance(spec, dict) or set(spec) != {"terms", "offset"}:
        raise ValueError("supply only terms and offset")
    terms, offset = spec["terms"], spec["offset"]
    if type(offset) is not int or abs(offset) > 8:
        raise ValueError("integer offset -8..8 required")
    if not isinstance(terms, list) or not 2 <= len(terms) <= 4:
        raise ValueError("2 to 4 terms required")
    coeff = {}
    for term in terms:
        if not isinstance(term, dict) or set(term) != {"feature", "weight"}:
            raise ValueError("each term needs feature and weight")
        f, w = term["feature"], term["weight"]
        if not isinstance(f, str) or f not in features or f in coeff:
            raise ValueError("distinct in-domain features required")
        if type(w) is not int or not 1 <= abs(w) <= 4:
            raise ValueError("nonzero integer weights -4..4 required")
        coeff[f] = w
    if not min(coeff.values()) < 0 < max(coeff.values()):
        raise ValueError("use both signs")
    return coeff, offset


def _graph_baseline(nx, graph):
    n = len(graph)
    kind = 0 if nx.is_tree(graph) else (1 if nx.is_bipartite(graph) else 2)
    domination = next(
        k
        for k in range(1, n + 1)
        if any(nx.is_dominating_set(graph, s) for s in combinations(graph, k))
    )
    return _GRAPH[kind], dict(
        n=n,
        edges=graph.size(),
        diameter=nx.diameter(graph),
        max_degree=max(d for _, d in graph.degree),
        matching=len(nx.max_weight_matching(graph)),
        domination=domination,
        clique=max(map(len, nx.find_cliques(graph))),
        independence=max(map(len, nx.find_cliques(nx.complement(graph)))),
    )


def _graph_reference(item):
    n, edges = item["n"], item["edges"]
    if type(n) is not int or not 4 <= n <= 7:
        raise ValueError("invalid graph order")
    adj = [0] * n
    for a, b in edges:
        if not 0 <= a < b < n or adj[a] & (1 << b):
            raise ValueError("invalid edge")
        adj[a] |= 1 << b
        adj[b] |= 1 << a
    distance = [
        [0 if i == j else (1 if adj[i] & (1 << j) else n) for j in range(n)] for i in range(n)
    ]
    for k in range(n):
        for row in distance:
            for j in range(n):
                row[j] = min(row[j], row[k] + distance[k][j])
    diameter = max(map(max, distance))
    if diameter >= n:
        raise ValueError("disconnected")
    odd = any(distance[0][a] % 2 == distance[0][b] % 2 for a, b in edges)
    kind = 0 if len(edges) == n - 1 else (2 if odd else 1)
    full = (1 << n) - 1
    domination, independence, clique = n, 0, 0
    matching = [0] * (1 << n)
    for subset in range(1, full + 1):
        size = subset.bit_count()
        selected, covered, degree_sum = subset, subset, 0
        v = (subset & -subset).bit_length() - 1
        rest = subset ^ (1 << v)
        best = matching[rest]
        while selected:
            bit = selected & -selected
            neighbors = adj[bit.bit_length() - 1]
            covered |= neighbors
            degree_sum += (neighbors & subset).bit_count()
            if bit & adj[v]:
                best = max(best, 1 + matching[rest ^ bit])
            selected ^= bit
        matching[subset] = best
        if covered == full:
            domination = min(domination, size)
        if degree_sum == 0:
            independence = max(independence, size)
        if degree_sum == size * (size - 1):
            clique = max(clique, size)
    return _GRAPH[kind], dict(
        n=n,
        edges=sum(x.bit_count() for x in adj) // 2,
        diameter=diameter,
        max_degree=max(x.bit_count() for x in adj),
        matching=matching[full],
        domination=domination,
        independence=independence,
        clique=clique,
    )


def _perm_baseline(p):
    from bisect import bisect_left

    def length(seq):
        tails = []
        for value in seq:
            at = bisect_left(tails, value)
            tails[at : at + 1] = [value]
        return len(tails)

    cycles = 0
    active = set(p)
    while active:
        v = min(active)
        cycles += 1
        while v in active:
            active.remove(v)
            v = p[v - 1]
    diff = [x - i for i, x in enumerate(p, 1)]
    inv = all(p[x - 1] == i for i, x in enumerate(p, 1))
    kind = 0 if inv else (1 if 0 not in diff else 2)
    return _PERM[kind], dict(
        n=len(p),
        cycles=cycles,
        max_shift=max(map(abs, diff)),
        excedances=sum(x > 0 for x in diff),
        inversions=sum(a > b for a, b in combinations(p, 2)),
        descents=sum(a > b for a, b in zip(p, p[1:])),
        lis=length(p),
        lds=length(reversed(p)),
    )


def _perm_reference(item):
    p = item["permutation"]
    n = len(p)
    if sorted(p) != list(range(1, n + 1)) or not 4 <= n <= 7:
        raise ValueError("invalid permutation")
    inverse = [0] * n
    up = [1] * n
    down = [1] * n
    seen = set()
    components = [{i} for i in range(1, n + 1)]
    inversions = 0
    for i, value in enumerate(p):
        inverse[value - 1] = i + 1
        seen.add(value)
        inversions += len(seen.intersection(range(value + 1, n + 1)))
        merged = components[i] | components[value - 1]
        for u in merged:
            components[u - 1] = merged
        for j in range(i):
            if p[j] < value:
                up[i] = max(up[i], up[j] + 1)
            else:
                down[i] = max(down[i], down[j] + 1)
    sizes = [len(s) for s in components]
    kind = 0 if max(sizes) <= 2 else (1 if min(sizes) > 1 else 2)
    shifts = [value - pos for value, pos in enumerate(inverse, 1)]
    return _PERM[kind], dict(
        n=n,
        cycles=len(set(map(frozenset, components))),
        max_shift=max(max(shifts), -min(shifts)),
        excedances=n - sum(i <= v for i, v in enumerate(inverse, 1)),
        inversions=inversions,
        descents=n - 1 - sum(p[i - 1] < p[i] for i in range(1, n)),
        lis=max(up),
        lds=max(down),
    )


def _verified(graph, item, case_id, features):
    reference = (_graph_reference if graph else _perm_reference)(item)
    if _encode(reference) != _encode((case_id, features)):
        raise ValueError("discrete independent verification failed")


def _stage(n):
    return "confirm" if n == 7 else "probe"


def _filename(case_id, stage):
    _features(case_id)
    return f"{case_id}-{stage}.json"


def _persist(file, raw):
    if file.exists():
        if file.read_bytes() != raw:
            raise ValueError("refusing to overwrite discrete inputs")
    else:
        with file.open("xb") as stream:
            stream.write(raw)


def build(folder: Path):
    """Build once offline. Only this operation requires NetworkX with the bundled atlas."""
    import networkx as nx

    store = {_filename(k, s): [] for k in _ORDER for s in ("probe", "confirm")}
    counts = Counter()
    for g in nx.graph_atlas_g():
        if not 4 <= len(g) <= 7 or not nx.is_connected(g):
            continue
        case_id, features = _graph_baseline(nx, g)
        n = len(g)
        item = dict(n=n, edges=sorted([min(a, b), max(a, b)] for a, b in g.edges))
        _verified(True, item, case_id, features)
        store[_filename(case_id, _stage(n))].append([item, features])
        counts[n] += 1
    if counts != {4: 6, 5: 21, 6: 112, 7: 853}:
        raise ValueError("unexpected connected graph counts")
    for n in range(4, 8):
        for p in permutations(range(1, n + 1)):
            case_id, features = _perm_baseline(p)
            item = dict(permutation=list(p))
            _verified(False, item, case_id, features)
            store[_filename(case_id, _stage(n))].append([item, features])
    folder.mkdir(parents=True, exist_ok=True)
    digests = {}
    for name, entries in store.items():
        if not entries or len({_encode(k) for k, _ in entries}) != len(entries):
            raise ValueError("empty or repeated class member")
        raw = _encode(entries)
        digests[name] = sha256(raw).hexdigest()
        _persist(folder / name, raw)
    manifest = dict(
        files=digests,
        order=_ORDER,
        graph_source="NetworkX graph_atlas_g from Read and Wilson (1998), An Atlas of Graphs",
        permutation_source="itertools.permutations",
        graph_counts=counts,
        permutation_counts={n: factorial(n) for n in range(4, 8)},
    )
    _persist(folder / "manifest.json", _encode(manifest))


def _manifest(folder):
    raw = (folder / "manifest.json").read_bytes()
    if sha256(raw).hexdigest() != _MANIFEST:
        raise ValueError("unknown discrete corpus")
    return json.loads(raw)


def cases(folder: Path):
    _manifest(folder)
    return [_prompt(k) for k in _ORDER]


@lru_cache(maxsize=12)
def _rows(key, stage, raw):
    parsed = json.loads(raw)
    for item, values in parsed:
        if _stage(values["n"]) != stage:
            raise ValueError("split mismatch")
        _verified(key in _GRAPH, item, key, values)
    return parsed


def _evaluate(folder, key, spec, stage):
    terms, offset = _linear(key, spec)
    file = _filename(key, stage)
    source = _manifest(folder)["files"][file]
    raw = (folder / file).read_bytes()
    if sha256(raw).hexdigest() != source:
        raise ValueError("discrete data changed")
    records = _rows(key, stage, raw)

    def slack(row):
        return offset + sum(c * row[k] for k, c in terms.items())

    margins = [slack(row) for _, row in records]
    at = min(range(len(records)), key=margins.__getitem__)
    obj, row = records[at]
    s = margins[at]
    invalid = sum(x < 0 for x in margins)
    tight = margins.count(0)
    if stage == "confirm":
        # Independent sides of the inequality. Re-use immutable membership/feature
        # checks keyed by the complete source bytes, never by path alone.
        for margin, (_, f) in zip(margins, records, strict=True):
            left = sum(w * f[k] for k, w in terms.items() if w > 0)
            right = sum(-w * f[k] for k, w in terms.items() if w < 0) - offset
            if left - right != margin:
                raise ValueError("margin disagreement")
        _verified(key in _GRAPH, obj, key, row)
    snapshot = json.loads(_encode(obj))
    used = {k: row[k] for k in terms}
    scope = "7" if stage == "confirm" else "4..6"
    witness = dict(object=snapshot, features=used, slack=s)
    role = "counterexample" if invalid else "least-slack example"
    summary = (
        f"{key} n={scope}: {invalid}/{len(records)} violate, {tight} equality. "
        f"First {role} at minimum slack {s}: {_encode(witness).decode()}. "
        "Only this finite set was checked."
    )
    out = dict(
        verdict="refute" if invalid else "support",
        summary=summary,
        witness=witness,
        n=len(records),
        minimum=s,
        equalities=tight,
        violations=invalid,
        informative=bool(invalid or 0 < tight < len(records)),
    )
    if stage == "confirm":
        out.update(source=source, method=_METHOD)
    return out


def probe(folder: Path, case_id: str, spec: dict):
    """Inspect n=4..6 only."""
    return _evaluate(folder, case_id, spec, "probe")


def confirm(folder: Path, case_id: str, spec: dict):
    """Private host scoring, n=7 only. Never expose as an exploration tool."""
    return _evaluate(folder, case_id, spec, "confirm")
