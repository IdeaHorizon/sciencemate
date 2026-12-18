"""USGS daily discharge, retrospective seven-day rolling-origin hindcasts.

The first six stations are development studies (2018 pilots, 2019-20
evaluation). The last six are new sites with 2021 pilots and 2022-23 targets.
Only the trusted grader should access raw/. Selection uses prefix/ alone.
Agency-approved observations are treated as available after each day ends.
The historical archive can contain later revisions, so this is not a vintage
real-time test. Each station is one task. Calendar days are not iid replicates.

Data: USGS National Water Information System, https://doi.org/10.5066/F7P55KJN,
accessed 2026-12-18. See https://waterdata.usgs.gov/citation/.
To prepare from the snapshot run
    python -m benchmarks.scientific_judgment.hydrology FOLDER --prepare
Add --download to fetch missing inputs. Upstream revisions fail the pinned
semantic hash check. --verify prints counts only and never discloses scores.
"""

from __future__ import annotations

import argparse
import csv
import io
import math
import statistics
from datetime import date, timedelta
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

METHODS = ["persistence", "seasonal", "trailing"]
BASELINE = "persistence"
DESCRIPTION = (
    "Pick one method for daily river discharge 7 days ahead over two later years. "
    "Predict Q(t) using persistence = Q(t-7), seasonal = fixed historical median "
    "for the target month, or trailing = mean of Q(t-13) through Q(t-7). "
    "Use rolling origins. Loss is MAE divided by mean discharge in the 8 pre-pilot "
    "years, dimensionless, lower is better. Each pilot costs 14 observed target days "
    "(42 method-day predictions), in order from January, April, July and October."
)
PILOT_DAYS = 14
N_DEVELOPMENT = 6
VERSION = "usgs-hindcast-v1"
_SOURCE = "https://api.waterdata.usgs.gov/ogcapi/v0/collections/daily/items"
# Frozen before scoring. Each tuple is a site, SHA256 of the selection prefix,
# SHA256 of all daily observations. Canonical format is sorted date,value LF.
_SITES = (
    (
        "01059000",
        "a334e1df803c5d9a76b87b991d5ec58744618105592462babb55021b88b5c990",
        "8392019938287ec8a9c91946b8944767df45b60e58c2bc8407f55f4b8a0dd4d3",
    ),
    (
        "01463500",
        "680d0586cfc74dbbb5dabf052018e30b00db4fc456379fffb54d13f7764a0448",
        "93b21db39de6949e4a1a8a0f9ee4b8536d2e2d1cfbc7ae74dd71efddac94bda9",
    ),
    (
        "02358000",
        "6dca6a2182edd372c3d2ac3cc665236c3cf8a613d1e9186647bf9d5efb28ff85",
        "078b0a67446442f8ffd3edc01ab010ce3da947551477db090c434a82af989762",
    ),
    (
        "08066500",
        "0779ceaa53a92a298f07c873c28efbc77e8e5ff9f828ac4ea32aca49bc697194",
        "684fcb7fd2c7e9149846e02ca7678a51937427af62335366f711fdccc3b1c65d",
    ),
    (
        "09402500",
        "bb3a3ae689512c734655a9af01ddbc6da60bc27cdfb778ca39f873023c3fcc4a",
        "6f2202fe23a458536436cc706b177b849b3243d8d928991d3b2bb4890d470858",
    ),
    (
        "12134500",
        "d0ee0efad56af34dbebc255940b370cd1d22bbaa82cc9036a9cfbdb2ce0b9098",
        "0db290c017e3d2c49e1f1399961bf63785f6b7fadaae683aa57b068152442c53",
    ),
    (
        "01184000",
        "b488ddff92918b7235414bbf166c560c290cd4572b10cac018f1f36df935e79c",
        "713ef9f5ecc4460fa161d099d3ecb30d4f8dbbcf7d5ded9dc9cb032197018615",
    ),
    (
        "01646500",
        "66309931528eddd443d4ea2001d70514910f3fc4a1f746c27bed4c6a4ee118b7",
        "41e781a39d0029c38344276912fcf26f232c2a9e9f7dc74a13a52ec77af0820d",
    ),
    (
        "02169500",
        "190eb4bd732623798a3629673b98b3f02ec6d2cea98015ffe3626dfe2e4a5e0b",
        "a0f87ce3a827fca3fb0877e0db88a277b85d9f5d492a20009ccc9ab6baec7eff",
    ),
    (
        "05420500",
        "95d7c27517f69e2830dbdc0e5754a2e967101e109baa52774bd8598f16f2cb58",
        "bfae8cdc98100deba10ff9ad66481d6027824b513eb3cccfed7472d0190e1355",
    ),
    (
        "08279500",
        "fd9d20cf4f1a341d02968772915d39e3742b2160c0d87d104933a7841e65d09f",
        "b16a0575710a7c7a9dbe05a2f12209da60ca2a12345ad4cfa9068766765f9667",
    ),
    (
        "11264500",
        "cbc68f345846dea37923e3deda4d9044f1472f3f7eb7641f4c2b00ab30a143c1",
        "0d3d4220407a31f75822b92c0ebced0d0131b4ccbae53f6bf9beec181695708c",
    ),
)
_INDEX = {
    f"hydro{i:02}": (*site, 2018 if i <= N_DEVELOPMENT else 2021)
    for i, site in enumerate(_SITES, start=1)
}


def _url(site, year):
    return (
        _SOURCE
        + "?"
        + urlencode(
            dict(
                f="csv",
                monitoring_location_id="USGS-" + site,
                time=f"{year - 8}-01-01/{year + 2}-12-31",
                parameter_code="00060",
                statistic_id="00003",
                limit=10000,
            )
        )
    )


def _check(data: bytes, expected: str):
    if sha256(data).hexdigest() != expected:
        raise ValueError("USGS snapshot changed")


def _snapshot(data: bytes, site: str, year: int):
    """Accept one complete series. No interpolation or positional date shifts."""
    start, stop = date(year - 8, 1, 1), date(year + 3, 1, 1)
    rows, series = {}, set()
    for r in csv.DictReader(io.StringIO(data.decode("utf-8-sig")), strict=True):
        d = date.fromisoformat(r["time"])
        if not start <= d < stop or d in rows or d.isoformat() != r["time"]:
            raise ValueError("duplicate or unexpected calendar day")
        if (
            r["monitoring_location_id"] != "USGS-" + site
            or not r["time_series_id"]
            or r["parameter_code"] != "00060"
            or r["statistic_id"] != "00003"
            or r["unit_of_measure"] != "ft^3/s"
            or r["approval_status"] != "Approved"
            or not 0 <= float(r["value"]) < math.inf
        ):
            raise ValueError("wrong gauge, invalid or unapproved daily discharge")
        rows[d] = r["value"]
        series.add(r["time_series_id"])
    if len(rows) != (stop - start).days or len(series) != 1:
        raise ValueError("incomplete or mixed series")
    if not any(float(v) > 0 for d, v in rows.items() if d.year < year):
        raise ValueError("zero calibration flow")
    return rows


def _canonical(rows, *, through=date.max):
    return "".join(f"{d},{v}\n" for d, v in sorted(rows.items()) if d <= through).encode("ascii")


def prepare(folder: Path, *, download=False):
    """Offline by default. Materialize exactly the pre-score subset for cases()."""
    folder = Path(folder)
    (folder / "prefix").mkdir(parents=True, exist_ok=True)
    for site, early, full, year in _INDEX.values():
        path = folder / "raw" / f"{site}.csv"
        if download and not path.exists():
            with urlopen(_url(site, year), timeout=60) as response:
                raw = response.read(5_000_000)
        else:
            raw = path.read_bytes()
        rows = _snapshot(raw, site, year)
        _check(_canonical(rows), full)
        prefix = _canonical(rows, through=date(year, 10, 14))
        _check(prefix, early)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        (folder / "prefix" / path.name).write_bytes(prefix)


def _fit(q: dict[date, float], year: int):
    before = sorted(d for d in q if year - 8 <= d.year < year)
    values = [q[d] for d in before]
    scale = statistics.fmean(values)
    monthly = {m: statistics.median(q[d] for d in before if d.month == m) for m in range(1, 13)}
    changes = math.fsum(abs(y - x) for x, y in zip(values, values[1:])) / math.fsum(values)
    amplitude = (max(monthly.values()) - min(monthly.values())) / scale
    return (
        scale,
        monthly,
        "high" if changes >= 0.15 else "low",
        "strong" if amplitude >= 1 else "weak",
    )


def _forecasts(q, monthly, target):
    origin = target - timedelta(days=7)
    return {
        "persistence": q[origin],
        "seasonal": monthly[target.month],
        "trailing": statistics.fmean(q[origin - timedelta(days=i)] for i in range(7)),
    }


def _score(q, fit, start, stop):
    """Half-open target window. History rolls, fitted scale and seasonal medians stay fixed."""
    scale, monthly = fit[:2]
    errors = {name: [] for name in METHODS}
    for i in range((stop - start).days):
        day = start + timedelta(days=i)
        for name, forecast in _forecasts(q, monthly, day).items():
            errors[name].append(abs(q[day] - forecast))
    return {k: statistics.fmean(values) / scale for k, values in errors.items()}


def cases(folder: Path) -> list[dict]:
    """Selection interface. The raw CSV and the grader need not exist in this process."""
    out = []
    for case_id, (site, early, _, year) in _INDEX.items():
        data = (Path(folder) / "prefix" / f"{site}.csv").read_bytes()
        _check(data, early)
        q = {
            date.fromisoformat(day): float(v)
            for day, v in csv.reader(io.StringIO(data.decode("ascii")))
        }
        fit = _fit(q, year)
        pilots = [
            _score(q, fit, date(year, m, 1), date(year, m, 1 + PILOT_DAYS)) for m in (1, 4, 7, 10)
        ]
        out.append(
            {
                "id": case_id,
                "lineage": "USGS-" + site,
                "description": (
                    f"US river gauge. Pre-pilot seasonality is {fit[3]} "
                    "(strong means the range of monthly medians reaches the historical mean). "
                    "High flashiness means summed absolute daily changes / total flow >= 0.15."
                ),
                "context": {"flashiness": fit[2]},
                "pilots": pilots,
            }
        )
    return out


def _reference_series(data, site, year, pin):
    """Separate CSV reader and calendar validation, no primary index or float arithmetic."""
    rows = csv.reader(io.StringIO(data.decode("utf-8-sig")), strict=True)
    keys = next(rows)
    indices = [
        keys.index(name)
        for name in (
            "monitoring_location_id",
            "time_series_id",
            "time",
            "value",
            "parameter_code",
            "statistic_id",
            "approval_status",
            "unit_of_measure",
        )
    ]
    ordered = sorted((tuple(r[i] for i in indices) for r in rows), key=lambda row: row[2])
    first = date(year - 8, 1, 1).toordinal()
    if len(ordered) != date(year + 3, 1, 1).toordinal() - first:
        raise ValueError("unexpected record count")
    h = sha256()
    values = []
    for i, (loc, series, day, value, parameter, statistic, status, unit) in enumerate(ordered):
        if (
            loc != "USGS-" + site
            or not series
            or series != ordered[0][1]
            or (parameter, statistic, status, unit) != ("00060", "00003", "Approved", "ft^3/s")
            or day != date.fromordinal(first + i).isoformat()
        ):
            raise ValueError("reference series mismatch")
        number = Fraction(value)
        if number < 0:
            raise ValueError("negative discharge")
        h.update((day + "," + value + "\n").encode("ascii"))
        values.append(number)
    if h.hexdigest() != pin:
        raise ValueError("reference snapshot changed")
    return values


def _exact(values, year, pilot_month=None):
    """Independent integer offsets, order statistics, and exact rational sums."""
    zero = date(year - 8, 1, 1).toordinal()
    cut = date(year, 1, 1).toordinal() - zero
    scale = sum(values[:cut]) / cut
    buckets = [[] for _ in range(13)]
    for i, value in enumerate(values[:cut]):
        buckets[date.fromordinal(zero + i).month].append(value)
    medians = {}
    for month, bucket in enumerate(buckets[1:], 1):
        bucket.sort()
        n = len(bucket)
        medians[month] = (bucket[(n - 1) // 2] + bucket[n // 2]) / 2
    if pilot_month is None:
        begin = date(year + 1, 1, 1).toordinal() - zero
        end = date(year + 3, 1, 1).toordinal() - zero
    else:
        begin = date(year, pilot_month, 1).toordinal() - zero
        end = begin + 14
    p = s = t = Fraction(0)
    for i in range(begin, end):
        y = values[i]
        p += abs(y - values[i - 7])
        s += abs(y - medians[date.fromordinal(zero + i).month])
        t += abs(7 * y - sum(values[i - 13 : i - 6])) / 7
    den = (end - begin) * scale
    return {"persistence": float(p / den), "seasonal": float(s / den), "trailing": float(t / den)}


def reference(folder: Path, case_id: str) -> dict[str, float]:
    """Second implementation starts from the agency CSV, never from primary predictions."""
    site, _, pin, year = _INDEX[case_id]
    raw = (Path(folder) / "raw" / f"{site}.csv").read_bytes()
    return _exact(_reference_series(raw, site, year, pin), year)


def _agree(got, wanted):
    if got.keys() != wanted.keys() or any(
        not math.isclose(got[k], wanted[k], rel_tol=1e-12, abs_tol=1e-12) for k in wanted
    ):
        raise ArithmeticError("forecast checkers disagree")


def holdout(folder: Path, case_id: str) -> dict[str, float]:
    """Host only. Fail closed on source drift or disagreement with the exact checker."""
    site, _, pin, year = _INDEX[case_id]
    raw = (Path(folder) / "raw" / f"{site}.csv").read_bytes()
    rows = _snapshot(raw, site, year)
    _check(_canonical(rows), pin)
    q = {d: float(v) for d, v in rows.items()}
    result = _score(q, _fit(q, year), date(year + 1, 1, 1), date(year + 3, 1, 1))
    _agree(result, reference(folder, case_id))
    return result


def verify(folder: Path):
    """Audit the two implementations without exposing any held-out performance."""
    for case in cases(folder):
        cid = case["id"]
        site, _, pin, year = _INDEX[cid]
        data = (Path(folder) / "raw" / f"{site}.csv").read_bytes()
        values = _reference_series(data, site, year, pin)
        for month, block in zip((1, 4, 7, 10), case["pilots"], strict=True):
            _agree(block, _exact(values, year, month))
        holdout(folder, cid)
    print(
        f"{len(_INDEX)} sites, {len(_INDEX) * 4} pilot blocks and "
        f"{len(_INDEX)} evaluation blocks verified"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if args.prepare or args.download:
        prepare(args.folder, download=args.download)
    if args.verify:
        verify(args.folder)
