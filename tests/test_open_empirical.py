"""Failure and comparison tests for the empirical arm. All data here are synthetic."""

from __future__ import annotations

from itertools import product
from pathlib import Path
from random import Random

import pytest

from benchmarks.open_science import empirical as e

A = dict(x="radius", y="velocity", by="none", stat="rank", direction="positive")


def table(n=24, case="rising"):
    result = []
    for j in range(n):
        if case == "rising":
            y = j
        elif case == "falling":
            y = -j
        elif case == "valley":
            y = abs(j - (n - 1) / 2)
        else:
            y = 1
        result.append(dict(radius=j, disk=j % 2, velocity=y))
    return result


@pytest.fixture
def folder(tmp_path, monkeypatch):
    fixture = dict(
        id="astro1",
        domain="astronomy",
        lineage="fixture",
        brief="test only",
        anchor=A,
        schema=e._schema("astro"),
    )
    entry = dict(public=fixture)
    for label, kind in [("probe", "rising"), ("confirm", "falling")]:
        rows = {label + str(i): v for i, v in enumerate(table(case=kind))}
        encoded = e._encode(dict(id=fixture["id"], phase=label, rows=rows))
        (tmp_path / label).mkdir()
        (tmp_path / label / "astro1.json").write_bytes(encoded)
        entry[label] = dict(sha256=e._digest(encoded), n=len(rows))
    manifest = e._encode({"cases": [entry]})
    monkeypatch.setattr(e, "_LOCK", e._digest(manifest))
    (tmp_path / "manifest.json").write_bytes(manifest)
    return tmp_path


def test_probe_never_opens_hidden_rows(folder, monkeypatch):
    hidden = folder / "confirm" / "astro1.json"
    orig = Path.read_bytes

    def sentinel(path):
        if path == hidden:
            pytest.fail("opened confirmation data")
        return orig(path)

    monkeypatch.setattr(Path, "read_bytes", sentinel)
    [case] = e.cases(folder)
    assert set(case) == {"domain", "id", "brief", "lineage", "schema", "anchor"}
    case["schema"]["properties"]["x"]["enum"].append("injected")
    assert e.probe(folder, case["id"], case["anchor"])["verdict"] == "support"
    with pytest.raises(ValueError):
        e.probe(folder, case["id"], dict(A, x="injected"))


def test_held_out_reversal_carries_correct_hash(folder):
    early = e.probe(folder, "astro1", A)
    late = e.confirm(folder, "astro1", A)
    assert (early["statistic"], late["statistic"]) == (1, -1)
    assert late["verdict"] == "refute"
    assert late["n"] == early["n"] == 24
    assert late["source"] == e._digest((folder / "confirm" / "astro1.json").read_bytes())
    assert early["source"] != late["source"]
    assert len(late["summary"]) < 500 and late["method"]
    assert e.confirm(folder, "astro1", dict(A, direction="negative"))["verdict"] == "support"


@pytest.mark.parametrize(
    "spec",
    [
        None,
        3,
        "radius",
        [],
        {},
        dict(A, by="radius"),
        dict(A, by="velocity"),
        dict(A, stat="variable"),
        dict(A, y="frequency"),
        dict(A, direction="both"),
        dict(A, y=None),
        dict(A, x=[]),
        dict(A, threshold=-1),
        dict(A, phase="confirm"),
    ],
)
def test_invalid_queries_do_not_open_rows(folder, spec):
    (folder / "probe" / "astro1.json").unlink()
    with pytest.raises(ValueError, match="supply"):
        e.probe(folder, "astro1", spec)


@pytest.mark.parametrize("cid", ["nonexistent", "../confirm/astro1", None, {}, False])
def test_bad_case_rejected_before_use_as_path(folder, cid):
    with pytest.raises(ValueError, match="unknown"):
        e.probe(folder, cid, A)


def test_manifest_modification_rejected(folder):
    (folder / "manifest.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="changed"):
        e.cases(folder)


def test_hidden_rows_substitution_does_not_change_probe(folder):
    hidden = folder / "confirm" / "astro1.json"
    hidden.write_bytes((folder / "probe" / "astro1.json").read_bytes())
    assert e.probe(folder, "astro1", A)["statistic"] == 1
    with pytest.raises(ValueError, match="changed"):
        e.confirm(folder, "astro1", A)
    hidden.unlink()
    with pytest.raises(ValueError, match="missing"):
        e.confirm(folder, "astro1", A)


@pytest.mark.parametrize("lot", ["flat", "constant_x", "short", "empty_strata", "starved_bend"])
def test_unresolved_instead_of_silent_abstention(lot):
    spec = A
    if lot == "flat":
        rows = table(case="flat")
    elif lot == "constant_x":
        rows = [dict(r, radius=1) for r in table()]
    elif lot == "short":
        rows = table(11)
    elif lot == "empty_strata":
        rows = [dict(r, disk=0) for r in table()]
        spec = dict(A, by="disk")
    else:
        rows = table(16)
        spec = dict(A, by="disk", stat="bend")
    result = e._interpret(rows, spec)
    assert result["verdict"] == "unresolved" and result["statistic"] is None


def test_bend_and_ties():
    rows = table(case="valley")
    assert e._interpret(rows, dict(A, stat="bend"))["statistic"] == 2
    assert e._interpret(rows, dict(A, stat="split"))["statistic"] == 0
    assert e._interpret(rows, A)["verdict"] == "refute"
    assert e._ranks([2, 2, 6, 1]) == [2.5, 2.5, 4, 1]
    tied = [dict(radius=x) for x in [1, 2, 2, 3, 1, 3]]
    low, high = e._groups(tied, "radius")
    assert len(low) == 2 and len(high) == 4
    assert set(r["radius"] for r in high) == {2, 3}


def test_exact_threshold_fails_strict_bound():
    # High group has 3 successes of 20 versus 0 of 20. Ties contribute zero.
    rows = [dict(radius=i, velocity=int(i >= 37)) for i in range(40)]
    result = e._interpret(rows, dict(A, stat="split"))
    assert result["statistic"] == 0.15 and result["verdict"] == "refute"
    negative = [dict(r, velocity=-r["velocity"]) for r in rows]
    reverse = e._interpret(negative, dict(A, stat="split", direction="negative"))
    assert reverse["statistic"] == -0.15 and reverse["verdict"] == "refute"


def test_confounding_flips_sign_in_both_strata():
    records = [
        dict(radius=10 * k + i, velocity=10 * k - i, disk=k) for k in [0, 1] for i in range(10)
    ]
    assert e._interpret(records, A)["verdict"] == "support"
    conditional = e._interpret(records, dict(A, by="disk"))
    assert conditional["verdict"] == "refute"
    assert conditional["statistic"] == -1


def test_checker_mismatch_aborts_rather_than_becoming_unresolved(monkeypatch, folder):
    monkeypatch.setattr(e, "_independent", lambda *_: [([24], None)])
    with pytest.raises(ValueError, match="cross-check"):
        e.confirm(folder, "astro1", A)
    monkeypatch.setattr(e, "_independent", lambda *_: [([24], 0.3)])
    with pytest.raises(ValueError, match="cross-check"):
        e.confirm(folder, "astro1", A)


@pytest.mark.parametrize("n", [12, 13, 27, 41, 81])
def test_discrete_tied_random_data_permutation_invariant(n):
    rng = Random(n)
    for count_x, count_y in product([1, 2, 5, 19], [2, 5, 35]):
        rows = [
            dict(
                radius=rng.randrange(count_x),
                velocity=rng.randrange(count_y),
                disk=rng.randrange(4),
            )
            for _ in range(n)
        ]
        for by, stat, direction in product(
            ("none", "disk"), ("rank", "split", "bend"), ("positive", "negative")
        ):
            spec = dict(A, by=by, stat=stat, direction=direction)
            first = e._interpret(rows, spec)
            rng.shuffle(rows)
            again = e._interpret(rows, spec)
            assert first["statistic"] == again["statistic"] and first["verdict"] == again["verdict"]
            assert len(first["summary"]) <= 500
