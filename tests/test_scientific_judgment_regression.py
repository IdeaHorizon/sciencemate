"""Known-answer, isolation and optional archive checks for the wind-tunnel task."""

import hashlib
import json
import math
import os
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from benchmarks.scientific_judgment import regression as fit


@pytest.fixture
def spectra(tmp_path, monkeypatch):
    """A linear function of log frequency plus known errors in the top three bins."""

    def generate(pilots=(1, 2), held=(3, 5), bad_member_hash=False):
        rows = []
        for v, shift in zip((31.7, 39.6, 55.5, 71.3), pilots + held, strict=True):
            for i in (7, 2, 0, 9, 5, 8, 6, 1, 4, 3):
                y = 100 + 2 * i + (shift if i >= 7 else 0)
                rows.append(f"{2**i}\t0\t0.1\t{v}\t0\t{y}\n")
        data = "".join(rows).encode()
        archive = tmp_path / "airfoil.zip"
        with zipfile.ZipFile(archive, "w") as z:
            z.writestr("sample.dat", data)
        lock = {
            "dataset": {
                "member": "sample.dat",
                "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                "member_sha256": hashlib.sha256(data).hexdigest() if not bad_member_hash else "",
            },
            "order_chord_m_angle_deg": [[0.1, 0.0]],
        }
        raw = json.dumps(lock).encode()
        (tmp_path / "split-lock.json").write_bytes(raw)
        monkeypatch.setattr(fit, "_LOCK", hashlib.sha256(raw).hexdigest())
        return tmp_path

    return generate


def test_complete_top_three_reserved_and_independent_recomputation(spectra, monkeypatch):
    folder = spectra()
    [case] = fit.cases(folder)
    assert case["id"] == "foil_1000_000"
    assert set(case) == {"id", "lineage", "description", "context", "pilots"}
    for block, expected in zip(case["pilots"], (1, 2), strict=True):
        assert block == pytest.approx(dict.fromkeys(fit.METHODS, expected))
    expected = pytest.approx(dict.fromkeys(fit.METHODS, 4))
    assert fit.holdout(folder, case["id"]) == expected
    monkeypatch.setattr(fit.np.linalg, "lstsq", None)
    monkeypatch.setattr(fit, "_sweeps", None)
    assert fit.reference(folder, case["id"]) == expected


def test_pilot_and_holdout_are_disjoint(spectra):
    [case] = fit.cases(spectra())
    cid = case["id"]
    original = fit.holdout(spectra(), cid)
    folder = spectra(held=(10, 15))
    assert fit.cases(folder) == [case]
    assert fit.holdout(folder, cid) != original
    folder = spectra(pilots=(8, 9))
    assert fit.cases(folder) != [case]
    assert fit.holdout(folder, cid) == original


@pytest.mark.parametrize("shape", ["curve", "rolloff"])
@pytest.mark.parametrize("training_bins", [7, 8])
def test_non_linear_bases_and_median_knot(shape, training_bins):
    mid = (training_bins - 1) / 2
    rows = []
    for i in range(training_bins + 3):
        term = i**2 if shape == "curve" else max(0, i - mid)
        rows.append((2**i, 110 + 2 * i - term))
    primary = fit._predict(rows)
    independent = fit._independent_curve({Decimal(f): Decimal(y) for f, y in rows})
    assert primary[shape] < 1e-9
    assert independent[shape] < Decimal("1e-9")
    assert primary["slope"] > 1.0


def test_unused_labels_are_never_parsed_as_floats(spectra, monkeypatch):
    folder = spectra()
    lock, data = fit._read(folder)
    before = fit.cases(folder)
    final = fit.holdout(folder, before[0]["id"])
    for hidden_speeds in (fit._PILOT, fit._FINAL):
        lines = []
        for row in data.splitlines():
            if float(row.split()[3]) in hidden_speeds:
                row = row.rsplit(b"\t", 1)[0] + b"\tredacted"
            lines.append(row)
        monkeypatch.setattr(fit, "_read", lambda folder, data=b"\n".join(lines): (lock, data))
        if hidden_speeds == fit._FINAL:
            assert fit.cases(folder) == before
        else:
            assert fit.holdout(folder, before[0]["id"]) == final


def test_neither_holdout_nor_pilot_accepts_mismatched_numbers(spectra, monkeypatch):
    folder = spectra()
    monkeypatch.setattr(fit, "_predict", lambda rows: dict.fromkeys(fit.METHODS, 42.0))
    with pytest.raises(ArithmeticError):
        fit.cases(folder)
    with pytest.raises(ArithmeticError):
        fit.holdout(folder, "foil_1000_000")


def test_rejects_protocol_or_data_drift_and_unknown_id(spectra):
    folder = spectra()
    with pytest.raises(KeyError):
        fit.holdout(folder, "unknown")
    (folder / "split-lock.json").write_text("{}")
    with pytest.raises(ValueError, match="protocol changed"):
        fit.cases(folder)
    (spectra() / "airfoil.zip").write_bytes(b"malformed")
    with pytest.raises(ValueError, match="archive changed"):
        fit.cases(folder)
    with pytest.raises(ValueError, match="source changed"):
        fit.cases(spectra(bad_member_hash=True))


@pytest.mark.skipif(not os.environ.get("REGRESSION_INPUTS"), reason="supply frozen UCI inputs")
def test_real_sweeps_grouping_and_two_independent_estimators():
    folder = Path(os.environ["REGRESSION_INPUTS"])
    audit = fit.verify(folder)
    assert audit["selected_sweeps"] == 48
    assert audit["selected_rows"] == 708
    assert audit["verified_rmse"] == 144
    assert audit["verified_aggregate"] == 36
    cases = fit.cases(folder)
    assert len({case["id"] for case in cases}) == len(cases) == 12
    assert len({case["lineage"] for case in cases[:6]}) == 6
    assert {case["lineage"] for case in cases[:6]} == {case["lineage"] for case in cases[6:]}
    for case in cases:
        pair = [other for other in cases if case["lineage"] == other["lineage"]]
        assert {c["context"]["incidence"] for c in pair} == {"zero", "inclined"}
        assert len(case["pilots"]) == 2
        actual = fit.holdout(folder, case["id"])
        independent = fit.reference(folder, case["id"])
        for block in [*case["pilots"], actual, independent]:
            assert set(block) == {"slope", "curve", "rolloff"}
            assert all(math.isfinite(v) and v >= 0 for v in block.values())
        assert all(abs(actual[m] - independent[m]) <= 1e-8 for m in fit.METHODS)
