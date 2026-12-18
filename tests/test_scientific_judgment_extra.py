"""SPARC transfer tests use manufactured data unless SPARC_INPUTS names the archive."""

import hashlib
import json
import math
import os
import zipfile
from pathlib import Path

import pytest

from benchmarks.scientific_judgment import extra


def _data(rows):
    return ("# Radius\tVobs\n" + "".join(f"{r}\t{v}\t1\n" for r, v in reversed(rows))).encode()


@pytest.mark.parametrize("n", [16, 17, 18, 19])
@pytest.mark.parametrize("model", ["linear", "asymptote"])
def test_known_regression_answers_shuffled_radii_and_unequal_quarters(n, model):
    rows = [(i, (30 + 2 * i if model == "linear" else 80 - 12 / i)) for i in range(1, n + 1)]
    for block in [1, 2, 3]:
        result = extra._checked(_data(rows), block)
        assert result[model] < 1e-8
        assert result["flat"] > 0.01


def test_scoring_uses_immediately_preceding_block_only_and_mae():
    rows = [(i, "unavailable") for i in range(1, 9)]
    rows.extend((i, 100) for i in range(9, 13))
    rows.extend(zip(range(13, 17), [100, 106, 99, 101], strict=True))
    expected = pytest.approx(dict.fromkeys(extra.METHODS, 2))
    assert extra._checked(_data(rows), 3) == expected


def test_decision_side_never_reads_outer_velocities():
    rows = [(i, 100 if i <= 12 else "redacted") for i in range(1, 17)]
    for block in (1, 2):
        assert extra._checked(_data(rows), block) == pytest.approx(dict.fromkeys(extra.METHODS, 0))
    with pytest.raises(ValueError):
        extra._checked(_data(rows), 3)


def test_reference_is_independent_and_failure_is_closed(monkeypatch):
    data = _data([(i, i) for i in range(1, 17)])
    monkeypatch.setattr(extra.np.linalg, "lstsq", None)
    monkeypatch.setattr(extra, "_fit", lambda raw, block: dict.fromkeys(extra.METHODS, 99.0))
    assert extra._exact(data, 3)["linear"] == 0
    with pytest.raises(ArithmeticError):
        extra._checked(data, 3)
    with pytest.raises(ValueError, match="radius"):
        extra._exact(data + b"1 1\n", 3)


def test_public_fields_only_and_refuses_input_drift(tmp_path, monkeypatch):
    archive = tmp_path / extra._ARCHIVE
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "Mock_rotmod.dat", _data([(i, 100 if i <= 12 else 102) for i in range(1, 17)])
        )
    pin = hashlib.sha256(archive.read_bytes()).hexdigest()
    locked = json.dumps(
        {
            "source": {"files": {archive.name: {"sha256": pin}}},
            "order": [{"galaxy": "Mock", "references": ["Ref01"]}],
        }
    ).encode()
    config = tmp_path / "split-lock.json"
    config.write_bytes(locked)
    monkeypatch.setattr(extra, "_LOCK", hashlib.sha256(locked).hexdigest())
    [case] = extra.cases(tmp_path)
    assert set(case) == {"context", "description", "id", "lineage", "pilots"}
    assert case["context"] == {}
    assert case["lineage"] == "sparc_Ref01"
    assert len(case["pilots"]) == 2
    expected = pytest.approx(dict.fromkeys(extra.METHODS, 2))
    assert extra.holdout(tmp_path, case["id"]) == expected
    assert extra.reference(tmp_path, case["id"]) == expected
    with pytest.raises(KeyError):
        extra.reference(tmp_path, "absent")
    archive.write_bytes(b"drift")
    with pytest.raises(ValueError, match="input changed"):
        extra.cases(tmp_path)
    config.write_text("{}")
    with pytest.raises(ValueError, match="protocol changed"):
        extra.cases(tmp_path)


@pytest.mark.skipif(not os.environ.get("SPARC_INPUTS"), reason="supply frozen SPARC data")
def test_24_held_galaxies_disjoint_by_reference():
    folder = Path(os.environ["SPARC_INPUTS"])
    audit = extra.verify(folder)
    assert audit["galaxies"] == 24
    assert audit["verified_pilot_mae"] == 144 and audit["verified_final_mae"] == 72
    cases = extra.cases(folder)
    assert len({case["id"] for case in cases}) == len({case["lineage"] for case in cases}) == 24
    references = [code for c in cases for code in c["lineage"].split("_")[1:]]
    assert len(set(references)) == len(references) == 34
    for case in cases:
        assert case["context"] == {} and len(case["pilots"]) == 2
        actual = extra.holdout(folder, case["id"])
        reference = extra.reference(folder, case["id"])
        for record in [*case["pilots"], actual, reference]:
            assert set(record) == {"flat", "linear", "asymptote"}
            assert all(math.isfinite(value) and value >= 0 for value in record.values())
        assert all(abs(actual[model] - reference[model]) <= 1e-8 for model in extra.METHODS)
