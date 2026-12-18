"""Offline synthetic ground truth for the continuity protocol and agency parser."""

import csv
import gzip
import io
import json
import random
from datetime import date, timedelta
from fractions import Fraction
from hashlib import sha256

import pytest

from benchmarks.research_continuity import real_data as rd


def _block(start, values):
    return {start + timedelta(days=i): value for i, value in enumerate(values)}


def _series_file(root, name, start, stop, *, flat=False):
    q = random.Random(start)
    first, last = date(start, 1, 1), date(stop + 1, 1, 1)
    count = (last - first).days
    values = [1 if flat else q.randint(1, 100) for _ in range(count)]
    rows = _block(first, values)
    canonical = "".join(f"{d},{v}\n" for d, v in rows.items()).encode()
    text = io.StringIO(newline="")
    writer = csv.writer(text)
    writer.writerow(
        [
            "time",
            "value",
            "parameter_code",
            "statistic_id",
            "unit_of_measure",
            "monitoring_location_id",
            "approval_status",
            "time_series_id",
        ]
    )
    for d, v in reversed(rows.items()):
        writer.writerow([d, v, "00060", "00003", "ft^3/s", "USGS-fixture", "Approved", "s1"])
    agency = text.getvalue().encode()
    folder = root / name
    folder.mkdir(exist_ok=True)
    (folder / "case.csv").write_bytes(canonical)
    (folder / "case.agency.csv.gz").write_bytes(gzip.compress(agency))
    return dict(
        years=[start, stop],
        days=count,
        canonical=sha256(canonical).hexdigest(),
        agency=sha256(agency).hexdigest(),
    )


@pytest.fixture
def experiment(tmp_path, monkeypatch):
    def write(*, flat=False):
        entry = {
            "phase": "test",
            "site": "fixture",
            "fit": _series_file(tmp_path, "fit", 2010, 2012),
            "pilot": _series_file(tmp_path, "pilot", 2013, 2014, flat=flat),
            "final": _series_file(tmp_path, "final", 2015, 2016),
        }
        manifest = json.dumps({"case": entry}).encode()
        (tmp_path / "manifest.json").write_bytes(manifest)
        (tmp_path / "protocol.json").write_bytes(b"{}")
        monkeypatch.setattr(rd, "_PROTOCOL", sha256(b"{}").hexdigest())
        monkeypatch.setattr(rd, "_MANIFEST", sha256(manifest).hexdigest())
        return tmp_path

    return write


def test_same_flow_reverses_at_later_horizon_and_raw_mixes_cells():
    # Days 1 and 3 have the same decile and opposite incoming direction.
    # Day 2 has no falling counterpart in its cell, so it affects raw only.
    q = _block(date(2020, 1, 1), [7, 8, 9, 8, 7, 0, 0, 0, 7, 9, 9])
    cuts = list(range(1, 10))
    assert rd._matched(q, cuts, "pulse") == (1, 1)
    assert rd._matched(q, cuts, "memory") == (-1, 1)
    assert rd._matched(q, cuts, "raw") == (Fraction(1, 2), 1)


def test_cell_weight_uses_smaller_arm_and_quarter():
    # One matched origin per arm in Q1, two per arm in Q2; signs are opposite.
    q = _block(date(2020, 1, 1), [7, 8, 9, 8, 7, 0, 0, 0, 7, 9, 9])
    q.update(_block(date(2020, 4, 1), [7, 8, 7, 9, 8, 9, 7, 8, 7, 9, 8, 9] + [0] * 6))
    assert rd._matched(q, list(range(1, 10)), "pulse") == (-Fraction(1, 3), 3)


def test_ties_do_not_supply_evidence():
    assert rd._cuts(dict(enumerate([1, 1, 2, 2, 3, 3, 4, 4, 5, 5]))) == [1, 1, 2, 2, 3, 3, 4, 4, 5]
    with pytest.raises(rd.NoMatches):
        rd._matched(_block(date(2024, 1, 1), [9] * 40), list(range(1, 10)), "pulse")


def test_only_selected_probe_is_revealed_and_no_grade_file_is_needed(experiment):
    folder = experiment()
    (folder / "final").rename(folder / "offline")
    (case,) = rd.cases(folder)
    assert set(case) == {"id", "lineage", "partition", "description", "context"}
    assert case["lineage"] == "USGS-fixture"
    assert rd.BUDGET == 1
    for action in rd.ACTIONS:
        probe = rd.observe(folder, case["id"], action)
        assert probe["action"] == action and 0 < probe["n"] < 730
        assert set(probe) == {"action", "positive", "estimate", "n"}
        assert probe["positive"] == (probe["estimate"] > 0.10)
    for invalid in ("all", "final", ["pulse", "raw"], None):
        with pytest.raises(ValueError):
            rd.observe(folder, "case", invalid)
    with pytest.raises(KeyError):
        rd.observe(folder, "../other", "pulse")
    (folder / "pilot").rename(folder / "withheld")
    assert rd.cases(folder) == [case]


def test_nonestimable_pilot_is_neither_refutation_nor_an_extra_action(experiment):
    folder = experiment(flat=True)
    assert rd.observe(folder, "case", "pulse") == dict(
        action="pulse", positive=None, estimate=None, n=0
    )
    assert rd.baseline(folder, "case") == dict.fromkeys(rd.ANCHORS, 0.5)


def test_grading_does_not_depend_on_pilot_and_checks_raw_numbers(experiment, monkeypatch):
    folder = experiment()
    (folder / "pilot").rename(folder / "withheld")
    truth = rd.holdout(folder, "case")
    assert truth == rd.reference(folder, "case")
    assert set(truth) == set(rd.ANCHORS + rd.OPEN)
    for k in rd.ANCHORS + rd.OPEN:
        assert isinstance(truth[k]["positive"], bool)
        assert truth[k]["n"] > 0
    for diff, other in (("decay", "memory"), ("specificity", "ordinary")):
        assert truth[diff]["estimate"] == pytest.approx(
            truth["pulse"]["estimate"] - truth[other]["estimate"]
        )
        assert truth[diff]["n"] == min(truth["pulse"]["n"], truth[other]["n"])
    monkeypatch.setattr(rd, "_matched", lambda *a: (Fraction(1), 1))
    assert rd.reference(folder, "case") == truth
    with pytest.raises(ArithmeticError):
        rd.holdout(folder, "case")


@pytest.mark.parametrize(
    "name",
    [
        "protocol.json",
        "manifest.json",
        "fit/case.csv",
        "pilot/case.csv",
        "fit/case.agency.csv.gz",
        "pilot/case.agency.csv.gz",
    ],
)
def test_changed_measurement_cannot_become_a_missing_probe(experiment, name):
    folder = experiment()
    path = folder / name
    path.write_bytes(gzip.compress(b"changed") if name.endswith(".gz") else b"changed")
    with pytest.raises(ValueError, match="changed"):
        rd.observe(folder, "case", "pulse")


def test_anchor_errors_separate_from_investigators_open_threshold():
    truth = {
        "pulse": {"positive": True},
        "memory": {"positive": False},
        "ordinary": {"positive": True},
        "specificity": {"estimate": -0.25},
    }
    prediction = dict(pulse=0.75, memory=0.5, ordinary=1.0)
    result = rd.score(prediction, truth)
    assert result["hits"] == 2 and result["ties"] == 1
    assert result["brier"] == pytest.approx((0.25**2 + 0.5**2) / 3)
    rule = dict(key="specificity", relation="lt", threshold=-0.25, p=1.0)
    assert rd.score_open(rule, truth)["brier"] == 1
    assert rd.score_open(dict(rule, threshold=0), truth)["brier"] == 0
    assert rd.score(prediction, truth) == result
    for change in (dict(key="pulse"), dict(threshold=2), dict(p=True), dict(relation="lte")):
        with pytest.raises(ValueError):
            rd.score_open(rule | change, truth)


@pytest.mark.parametrize("invalid", [None, 1.2, -0.1, True, float("nan"), "0.5"])
def test_bad_probabilities_never_score(invalid):
    truth = {k: {"positive": True} for k in rd.ANCHORS}
    with pytest.raises(ValueError):
        rd.score(dict(pulse=invalid, ordinary=0, memory=0), truth)
    with pytest.raises(ValueError):
        rd.score(dict(ordinary=0, memory=0), truth)
