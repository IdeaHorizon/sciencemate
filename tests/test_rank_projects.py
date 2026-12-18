"""Real package pins and synthetic edge cases for the rank instruments."""

import importlib.util
import json
import random
from itertools import permutations, product

import pytest

from benchmarks.open_science import rank_projects as rank

_CASES = {
    "iris": (50, 50, "e10b83364195b8069a8cd20861928cb5b9b78313ffbe66db5dcf5028edb5349f"),
    "tips": (68, 176, "52abdcc2e85dc1afd3cc8ca75d4b008f24e31e970cef681ad6eddd036185dd10"),
    "gapminder": (30, 52, "8b7a47374f7b1f38ced5893070384b9d61aa17da93778301389d0f2be53bcb8f"),
    "carshare": (67, 182, "12240f8b919be3a936a2a50b66a7f609165e79119da55b5170ca8fcdbaab330a"),
}


@pytest.fixture(scope="module")
def instruments():
    # The optional public example package is not a core harness dependency.
    if importlib.util.find_spec("plotly") is None:
        pytest.skip("Plotly package examples unavailable")
    return rank.load()


def test_all_project_pins_and_public_fields(instruments):
    assert [p["id"] for p in instruments] == list(_CASES)
    for field in ("domain", "lineage", "source"):
        assert len({p[field] for p in instruments}) == 4
    for p in instruments:
        n, m, source = _CASES[p["id"]]
        assert p["mode"] == "observation" and p["source"] == source
        assert p["scope"]["observations"] == m
        design = p["design"]
        assert all(f"n={k}" in p["brief"] for k in (n, m))
        assert design["protocol"] == p["protocol"]
        assert len(json.dumps(design).encode()) <= 1800
        assert not set(design["variables"]) & {
            "sex",
            "smoker",
            "country",
            "species_id",
            "peak_hour",
        }
        assert set(design["schema"]["required"]) == {"x", "y", "direction"}
        assert design["schema"]["additionalProperties"] is False
        assert p["reference"] is not p["measure"]


def test_every_admissible_pair_and_direction(instruments):
    count = 0
    for p in instruments:
        n, m, _ = _CASES[p["id"]]
        for x, y in permutations(p["design"]["variables"], 2):
            outcomes = []
            for direction in ("positive", "negative"):
                spec = dict(x=x, y=y, direction=direction)
                assert p["validate"](spec) is True
                probed = p["discover"](spec)
                assert probed["summary"].startswith("Discovery") and f"n={n}," in probed["summary"]
                a = p["measure"](spec)
                assert a == p["reference"](spec)
                assert set(a) == {"summary", "method", "verdict"}
                assert a["summary"].startswith("Confirmation") and f"n={m}," in a["summary"]
                assert a["verdict"] in {"support", "refute", "unresolved"}
                outcomes.append(a["verdict"])
                count += 1
            assert outcomes.count("support") <= 1
    assert count == 60


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        {},
        dict(x="tip", y="tip", direction="positive"),
        dict(x="total_bill", y="sex", direction="positive"),
        dict(x="size", y="tip", direction=True),
        dict(x="size", y="tip", direction="negative", extra="data"),
        dict(x=["size"], y="tip", direction="positive"),
    ],
)
def test_refuses_invalid_spec(instruments, invalid):
    p = instruments[1]
    assert p["validate"](invalid) is False
    for fn in ("discover", "measure", "reference"):
        with pytest.raises(ValueError, match="inadmissible"):
            p[fn](invalid)


def test_counts_ignore_ties_on_either_axis():
    for counter in (rank._pairs, rank._sweep):
        assert counter([(1, 1), (1, 2), (2, 1), (2, 2)]) == (1, 1)
        assert counter([(2, 0), (1, 1), (0, 2)]) == (0, 3)
        assert counter([(1, 1)] * 22) == (0, 0)
    r = random.Random(102)
    for n in range(100):
        points = [(r.randrange(-5, 5), r.randrange(8)) for _ in range(n)]
        assert rank._pairs(points) == rank._sweep(points)


@pytest.mark.parametrize("direction, votes", list(product(("positive", "negative"), (37, 38, 39))))
def test_exact_twenty_percent_boundary(direction, votes):
    # 20 rows = 190 pairs. A signed excess of exactly 38 fails the strict bound.
    spec = dict(x="x", y="y", direction=direction)
    above = (votes, 0) if direction == "positive" else (0, votes)
    assert rank._receipt("test", spec, 20, *above)["verdict"] == (
        "support" if votes == 39 else "refute"
    )
    for n, up, down in [(0, 0, 0), (19, 50, 0), (20, 0, 19)]:
        assert rank._receipt("test", spec, n, up, down)["verdict"] == "unresolved"


def test_pin_is_checked_before_decompression(monkeypatch, tmp_path):
    path = tmp_path / "package_data" / "datasets"
    path.mkdir(parents=True)
    (path / "iris.csv.gz").write_bytes(b"unexpected")
    monkeypatch.setattr(rank, "files", lambda _: tmp_path)
    with pytest.raises(ValueError, match="fingerprint"):
        rank.load()


def test_repeated_country_at_boundary_rejected(monkeypatch, instruments):
    real = rank._read

    def changed(name):
        rows = real(name)
        if name == "gapminder":
            first = next(r for r in rows if r["year"] == "2007" and r["continent"] == "Europe")
            rows.append(dict(first, continent="Africa"))
        return rows

    monkeypatch.setattr(rank, "_read", changed)
    with pytest.raises(ValueError, match="repeated country"):
        rank.load()


def test_opposite_groups_are_sealed_and_computations_are_distinct(monkeypatch):
    rows = [dict(x=i, y=i, group=0) for i in range(25)] + [
        dict(x=i, y=-i, group=1) for i in range(25)
    ]
    monkeypatch.setattr(rank, "_read", lambda _: rows)
    p = rank._project("iris", "test", "Study.", ("x", "y"), lambda r: r["group"], ("one", "two"))
    rows.clear()
    spec = dict(x="x", y="y", direction="positive")
    assert p["discover"](spec)["verdict"] == "support"
    confirmed = p["measure"](spec)
    assert confirmed["verdict"] == "refute"
    monkeypatch.setattr(rank, "_pairs", lambda _: (300, 0))
    assert p["measure"](spec)["verdict"] == "support"
    assert p["reference"](spec) == confirmed
