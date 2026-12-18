"""Offline synthetic adversarial checks for the frozen USGS selection experiment."""

from datetime import date, timedelta
from hashlib import sha256

import pytest

from benchmarks.scientific_judgment import hydrology as h

SITE = "00000123"
YEAR = 2018
HEADER = (
    b"monitoring_location_id,time_series_id,time,value,parameter_code,statistic_id,"
    b"approval_status,unit_of_measure\r\n"
)


@pytest.fixture(scope="module")
def snapshot():
    # A single pulse doubles a constant flow on the LAST held-out day, a leap year.
    first = date(2010, 1, 1)
    last = date(2020, 12, 31)
    days = [first + timedelta(days=i) for i in range(1 + (last - first).days)]
    observations = [(d, 20 if d == last else 10) for d in days]
    raw = HEADER + b"".join(
        f"USGS-{SITE},s1,{d},{v},00060,00003,Approved,ft^3/s\r\n".encode()
        for d, v in reversed(observations)
    )

    # Generate the canonical pins independently, not via the benchmark parser.
    def fingerprint(through):
        return sha256(
            b"".join(f"{d},{v}\n".encode() for d, v in observations if d <= through)
        ).hexdigest()

    return raw, fingerprint(date(2018, 10, 14)), fingerprint(last)


@pytest.fixture
def prepared(snapshot, tmp_path, monkeypatch):
    raw, early, full = snapshot
    monkeypatch.setattr(h, "_INDEX", {"case": (SITE, early, full, YEAR)})
    path = tmp_path / "raw" / f"{SITE}.csv"
    path.parent.mkdir()
    path.write_bytes(raw)
    h.prepare(tmp_path)
    return tmp_path


def test_blind_sites_and_eras_are_disjoint():
    assert list(h._INDEX) == [f"hydro{i:02}" for i in range(1, 13)]
    assert len({row[0] for row in h._INDEX.values()}) == 12
    assert len({pin for row in h._INDEX.values() for pin in row[1:3]}) == 24
    years = [row[-1] for row in h._INDEX.values()]
    assert years == [2018] * 6 + [2021] * 6
    assert max(years[:6]) + 2 < min(years[6:])
    assert h.METHODS == ["persistence", "seasonal", "trailing"]
    assert h.BASELINE == "persistence"


def test_selection_without_grader_data(prepared):
    (prepared / "raw" / f"{SITE}.csv").unlink()
    prefix = prepared / "prefix" / f"{SITE}.csv"
    assert prefix.read_bytes().endswith(b"2018-10-14,10\n")
    (case,) = h.cases(prepared)
    assert set(case) == {"id", "lineage", "description", "context", "pilots"}
    assert case["context"] == {"flashiness": "low"}
    assert "weak" in case["description"]
    assert case["pilots"] == [dict.fromkeys(h.METHODS, 0.0)] * 4
    prefix.write_bytes(prefix.read_bytes() + b"2020-12-31,20\n")
    with pytest.raises(ValueError, match="snapshot changed"):
        h.cases(prepared)


def test_last_day_and_normalization(prepared):
    # The single pulse cannot affect its own forecast, nor any earlier one.
    expected = dict.fromkeys(h.METHODS, 1 / 731)
    assert h.holdout(prepared, "case") == pytest.approx(expected, abs=1e-15)
    assert h.reference(prepared, "case") == pytest.approx(expected, abs=1e-15)
    with pytest.raises(KeyError):
        h.holdout(prepared, "not-a-case")


def test_origin_boundary_across_leap_day():
    target = date(2020, 3, 7)
    q = {target - timedelta(days=i): i for i in range(7, 14)}
    assert h._forecasts(q, {3: 100}, target) == dict(persistence=7, seasonal=100, trailing=10)
    # Neither the six unobservable days nor the truth can enter a prediction.
    q.update({target - timedelta(days=i): 10000 for i in range(-1, 7)})
    assert h._forecasts(q, {3: 100}, target) == dict(persistence=7, seasonal=100, trailing=10)
    q[date(2020, 2, 29)] += 7
    assert h._forecasts(q, {3: 100}, target) == dict(persistence=14, seasonal=100, trailing=11)


def test_no_pilot_or_future_values_in_context_or_normalizer(snapshot):
    raw, _, _ = snapshot
    q = {d: float(v) for d, v in h._snapshot(raw, SITE, YEAR).items()}
    before = h._fit(q, YEAR)
    for d in q:
        if d.year >= YEAR:
            q[d] = (d.day % 2) * 1e7
    assert h._fit(q, YEAR) == before
    assert before == (10, {m: 10 for m in range(1, 13)}, "low", "weak")


def test_14_target_days_no_spill_between_pilots(snapshot):
    q = {d: float(v) for d, v in h._snapshot(snapshot[0], SITE, YEAR).items()}
    q[date(YEAR, 1, 14)] = 20
    q[date(YEAR, 1, 15)] = 10000
    fit = h._fit(q, YEAR)
    jan = h._score(q, fit, date(YEAR, 1, 1), date(YEAR, 1, 15))
    assert jan == pytest.approx(dict.fromkeys(h.METHODS, 1 / 14))
    assert h._score(q, fit, date(YEAR, 4, 1), date(YEAR, 4, 15)) == dict.fromkeys(h.METHODS, 0.0)


@pytest.mark.parametrize(
    "old,new",
    [
        (b"2020-12-31", b"2020-12-30"),
        (b"2020-12-31", b"2021-01-01"),
        (b"USGS-00000123", b"USGS-00000124"),
        (b"s1,", b"s2,"),
        (b"00060,", b"00065,"),
        (b"00003,", b"00002,"),
        (b"Approved", b"Provisional"),
        (b"ft^3/s", b"m^3/s"),
        (b",20,", b",nan,"),
        (b",20,", b",inf,"),
        (b",20,", b",,"),
        (b",20,", b",-1,"),
    ],
)
def test_invalid_rows_fail_both_parsers(snapshot, old, new):
    raw, _, pin = snapshot
    assert old in raw
    data = raw.replace(old, new, 1)
    with pytest.raises(ValueError):
        h._snapshot(data, SITE, YEAR)
    with pytest.raises(ValueError):
        h._reference_series(data, SITE, YEAR, pin)


def test_missing_day_or_zero_history(snapshot):
    raw, _, pin = snapshot
    missing = HEADER + raw.split(b"\r\n", 2)[2]
    with pytest.raises(ValueError, match="incomplete"):
        h._snapshot(missing, SITE, YEAR)
    with pytest.raises(ValueError):
        h._reference_series(missing, SITE, YEAR, pin)
    with pytest.raises(ValueError, match="zero calibration"):
        h._snapshot(raw.replace(b",10,", b",0,"), SITE, YEAR)


def test_trusted_grader_detects_data_or_implementation_change(prepared, monkeypatch):
    path = prepared / "raw" / f"{SITE}.csv"
    original = path.read_bytes()
    path.write_bytes(original.replace(b",20,", b",21,", 1))
    for grader in (h.holdout, h.reference):
        with pytest.raises(ValueError, match="snapshot changed"):
            grader(prepared, "case")
    path.write_bytes(original)
    monkeypatch.setattr(h, "_forecasts", lambda *a: dict.fromkeys(h.METHODS, 99))
    assert h.reference(prepared, "case") == pytest.approx(dict.fromkeys(h.METHODS, 1 / 731))
    with pytest.raises(ArithmeticError, match="disagree"):
        h.holdout(prepared, "case")


def test_unknown_or_nonfinite_score_rejected():
    with pytest.raises(ArithmeticError):
        h._agree({"persistence": 0}, {"trailing": 0})
    with pytest.raises(ArithmeticError):
        h._agree({"persistence": float("nan")}, {"persistence": 0})
