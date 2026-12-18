"""Bounded discovery and holdout checks. No external data or provider."""

from __future__ import annotations

import json
from collections import Counter
from itertools import combinations, permutations
from pathlib import Path

import pytest

from benchmarks.open_science import discrete as d


@pytest.fixture(scope="module")
def lab(tmp_path_factory):
    pytest.importorskip("networkx")
    folder = tmp_path_factory.mktemp("finite")
    d.build(folder)
    return folder


def hypothesis(a, b, *, wa=1, wb=-1, k=0):
    return dict(terms=[dict(feature=a, weight=wa), dict(feature=b, weight=wb)], offset=k)


def test_exact_population_partition_and_no_shift_of_known_split(lab):
    entries = d.cases(lab)
    assert [c["domain"] for c in entries] == ["graph_theory", "combinatorics"] * 3
    assert len({c["lineage"] for c in entries}) == len(entries) == 6
    assert len({c["id"] for c in entries}) == 6
    assert all(set(c) == {"id", "domain", "lineage", "brief", "schema", "anchor"} for c in entries)
    graph_counts = Counter()
    seen = set()
    perms = set()
    for c in entries:
        key = c["id"]
        for phase, call in [("probe", d.probe), ("confirm", d.confirm)]:
            group = json.loads((lab / f"{key}-{phase}.json").read_bytes())
            for item, feature in group:
                token = d._encode(item)
                assert token not in seen
                seen.add(token)
                n = feature["n"]
                assert 4 <= n <= 7 and (n == 7) == (phase == "confirm")
                if c["domain"] == "graph_theory":
                    graph_counts[n] += 1
                else:
                    perms.add(tuple(item["permutation"]))
            res = call(lab, key, c["anchor"])
            assert res["n"] == len(group)
            assert len(res["summary"]) <= 500 and "finite" in res["summary"]
            assert res["witness"]["object"] in [obj for obj, _ in group]
            assert (res["verdict"] == "refute") == bool(res["violations"])
            assert ("source" in res) == ("method" in res) == (phase == "confirm")
    assert graph_counts == {4: 6, 5: 21, 6: 112, 7: 853}
    assert perms == {p for n in range(4, 8) for p in permutations(range(1, n + 1))}


def test_permutation_three_cycle_and_displaced_fixed_point():
    # Regression for incorrect initialization of the independent orbit finder.
    assignment = [1, 3, 4, 2]
    expected = (
        "permutation_remaining",
        dict(n=4, cycles=2, descents=1, excedances=2, inversions=2, lis=3, lds=2, max_shift=2),
    )
    assert d._perm_reference(dict(permutation=assignment)) == expected
    assert d._perm_baseline(assignment) == expected


@pytest.mark.parametrize("p", [[1, 1, 3, 4], [0, 1, 2, 3], [1, 2, 3], list(range(1, 9))])
def test_invalid_permutation(p):
    with pytest.raises(ValueError):
        d._perm_reference(dict(permutation=p))


def test_graph_metrics_and_disagreement():
    edges = [[0, 1], [1, 2], [2, 3], [0, 3]]
    obj = dict(n=4, edges=edges)
    key, metrics = d._graph_reference(obj)
    assert key == "graph_even_cycles"
    assert metrics == dict(
        n=4, edges=4, matching=2, independence=2, clique=2, diameter=2, domination=2, max_degree=2
    )
    with pytest.raises(ValueError, match="independent verification"):
        d._verified(True, obj, key, dict(metrics, diameter=3))
    for wrong in [edges[:2], edges + [[1, 1]], edges + [[0, 1]], edges + [[1, 5]]]:
        with pytest.raises(ValueError):
            d._graph_reference(dict(n=4, edges=wrong))


def test_sharp_identity_loose_and_refutation_graded_separately(lab):
    key = "graph_trees"
    identity = hypothesis("n", "edges", k=-1)
    loose = hypothesis("n", "edges")
    sharp = hypothesis("n", "diameter", k=-1)
    bad = hypothesis("max_degree", "diameter")
    for call in (d.probe, d.confirm):
        a, b, c, e = [call(lab, key, s) for s in (identity, loose, sharp, bad)]
        assert not a["informative"] and a["minimum"] == 0 and a["equalities"] == a["n"]
        assert not b["informative"] and b["minimum"] == 1 and b["equalities"] == 0
        assert c["informative"] and c["minimum"] == 0 and 0 < c["equalities"] < c["n"]
        assert e["informative"] and e["minimum"] < 0 and e["violations"] > 0
        assert e["verdict"] == "refute"
        assert c["verdict"] == a["verdict"] == b["verdict"] == "support"
        witness = e["witness"]
        k, values = d._graph_reference(witness["object"])
        assert key == k and values["max_degree"] - values["diameter"] == e["minimum"]


def test_exploration_pass_is_not_a_theorem(lab):
    # A complete graph with 7 vertices gives 21 edges. The order-6
    # complete graph has only 15. The assistant must not see the former in probe.
    key = "graph_odd_cycles"
    spec = hypothesis("n", "edges", wa=2, k=3)
    assert d.probe(lab, key, spec)["verdict"] == "support"
    result = d.confirm(lab, key, spec)
    assert result["verdict"] == "refute" and result["minimum"] == -4
    obj = result["witness"]["object"]
    assert obj["n"] == 7
    assert {tuple(edge) for edge in obj["edges"]} == set(combinations(range(7), 2))
    # A caller cannot edit later results by mutating a returned witness.
    obj.clear()
    assert len(d.confirm(lab, key, spec)["witness"]["object"]["edges"]) == 21


def test_probe_does_not_open_confirmation_and_cached_rows_do_not_bypass_digest(
    lab, tmp_path, monkeypatch
):
    case = d.cases(lab)[0]
    key = case["id"]
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes((lab / manifest.name).read_bytes())
    file = tmp_path / f"{key}-probe.json"
    file.write_bytes((lab / file.name).read_bytes())
    reads = []
    real = Path.read_bytes

    def track(file):
        reads.append(file.name)
        return real(file)

    monkeypatch.setattr(Path, "read_bytes", track)
    expected = d.probe(tmp_path, key, case["anchor"])
    assert [manifest.name, file.name] == reads
    assert expected == d.probe(lab, key, case["anchor"])
    for victim, diagnostic in [
        (file, "discrete data changed"),
        (manifest, "unknown discrete corpus"),
    ]:
        victim.write_bytes(victim.read_bytes() + b" ")
        with pytest.raises(ValueError, match=diagnostic):
            d.probe(tmp_path, key, case["anchor"])


def test_input_replay_is_idempotent_and_conflicts_fail(lab, tmp_path):
    d.build(lab)
    f = tmp_path / "graph_trees-probe.json"
    f.write_bytes(b"existing")
    with pytest.raises(ValueError, match="refusing"):
        d.build(tmp_path)
    assert f.read_bytes() == b"existing"


@pytest.mark.parametrize(
    "spec",
    [
        None,
        {},
        dict(terms=[], offset=0),
        dict(hypothesis("n", "edges"), scope="confirm"),
        dict(hypothesis("n", "edges"), terms=[{}] * 2),
        dict(hypothesis("n", "edges"), terms=[[1, 2], [3, 4]]),
        dict(hypothesis("n", "edges"), terms=[{"weight": 1, "feature": "n"}] * 5),
        hypothesis("n", "n"),
        hypothesis("n", "cycles"),
        hypothesis("n", []),
        hypothesis("n", "edges", wa=0),
        hypothesis("n", "edges", wa=5),
        hypothesis("n", "edges", wa=False),
        hypothesis("n", "edges", wa=-1),
        hypothesis("n", "edges", k=True),
        hypothesis("n", "edges", k=-9),
        hypothesis("n", "edges", k=float("inf")),
        hypothesis("n", "edges", k=0.0),
    ],
)
def test_invalid_requests_never_read_a_file(spec, tmp_path):
    with pytest.raises(ValueError):
        d.confirm(tmp_path, "graph_trees", spec)
    with pytest.raises(ValueError):
        d.probe(tmp_path, "../../target", spec)


def test_fresh_case_returns_no_shared_mutable_state(lab):
    case = d.cases(lab)[0]
    case["schema"].clear()
    case["anchor"]["terms"].clear()
    later = d.cases(lab)[0]
    assert later["schema"] and later["anchor"]["terms"]
