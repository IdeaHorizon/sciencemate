"""Observational hydrology, one pre-outcome diagnostic per agent and project.

USGS National Water Information System (https://doi.org/10.5066/F7P55KJN),
accessed 2026-12-18. Run with the precommitted real/protocol.json and manifest.
Cases read fit/ only. Observations read fit/ and pilot/ only. The evaluator
must withhold final/ and freeze all target choices before opening it.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import math
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from statistics import fmean, median

VERSION = "hydro-direction-v1"
ANCHORS = ("pulse", "memory", "ordinary")
OPEN = ("normal_week", "decay", "specificity")
ACTIONS = {
    "pulse": "Matched high flow, next day.",
    "memory": "Matched high flow, seven days later.",
    "ordinary": "Matched ordinary flow, next day.",
    "normal_week": "Matched ordinary flow, seven days later.",
    "raw": "High flow next day, ignoring decile and quarter matching.",
}
BUDGET = 1
N_DEVELOPMENT = 12
DESCRIPTION = (
    "Does recent direction predict a further rise at similar river discharge? "
    "Delta = P(Q[t+h]>Q[t] | Q[t]>Q[t-1]) minus P(Q[t+h]>Q[t] | Q[t]<Q[t-1]). "
    "Ignore flat origins. Match within pre-pilot discharge decile and calendar quarter. "
    "Weight by min(rising count, falling count) in each cell. n sums these weights, "
    "not independent events. High is deciles 8-10, ordinary 4-7. "
    "Predict P(delta > 0.10) separately for pulse (high, 1 day), memory (high, "
    "7 days), ordinary (ordinary, 1 day) in a separate later two-year period. "
    "Choose one early two-year diagnostic. All estimates are signed probability "
    "differences. Open tests: normal_week = ordinary flow at 7 days, decay = pulse "
    "minus memory, specificity = pulse minus ordinary. Derived n is the lower n. "
    "A pilot with n=0 gives no evidence and uses the observation budget. "
    "These are observational signatures. Conditioning cannot establish a cause."
)
_PROTOCOL = "b00e66efe9ffd3ff7f078117de4d01808c2c662b21262f6d47bb803e74f47cd1"
_MANIFEST = "e1a4d630aedc23a4a63f21c458155f15441fcf8beb060adfafbf9b3e6b016d0b"
_BANDS = {
    "pulse": (8, 10, 1),
    "memory": (8, 10, 7),
    "ordinary": (4, 7, 1),
    "normal_week": (4, 7, 7),
    "raw": (8, 10, 1),
}


class NoMatches(ValueError):
    """No overlap in observed rising and falling groups."""


def _checked(path, digest, *, compressed=False):
    data = path.read_bytes()
    if compressed:
        data = gzip.decompress(data)
    if sha256(data).hexdigest() != digest:
        raise ValueError("data or protocol changed")
    return data


def _manifest(folder):
    _checked(Path(folder) / "protocol.json", _PROTOCOL)
    return json.loads(_checked(Path(folder) / "manifest.json", _MANIFEST))


def _canonical(folder, cid, entry, split):
    raw = _checked(Path(folder) / split / (cid + ".csv"), entry[split]["canonical"])
    result = {}
    for line in raw.decode("ascii").splitlines():
        day, flow = line.split(",")
        result[date.fromisoformat(day)] = Decimal(flow)
    return result


def _traits(q):
    v = list(q.values())
    total = sum(v)
    changes = sum(abs(a - b) for a, b in zip(v, v[1:]))
    months = [median([value for day, value in q.items() if day.month == m]) for m in range(1, 13)]
    return (
        "high" if changes >= Decimal("0.15") * total else "low",
        "strong" if (max(months) - min(months)) * len(v) >= total else "weak",
    )


def cases(folder: Path) -> list[dict]:
    """Fixed archived order. Covariates use the three calibration years only."""
    result = []
    for cid, entry in _manifest(folder).items():
        flash, season = _traits(_canonical(folder, cid, entry, "fit"))
        result.append(
            dict(
                id=cid,
                partition=entry["phase"],
                lineage="USGS-" + entry["site"],
                context={"flashiness": flash},
                description=(
                    f"US river. Pre-pilot flashiness {flash}, seasonality {season}. "
                    "High flashiness requires summed absolute daily changes / total flow >=0.15. "
                    "Strong seasonality requires monthly median range >= mean flow."
                ),
            )
        )
    return result


def _cuts(fit):
    ordered = sorted(fit.values())
    return [ordered[(len(ordered) * k - 1) // 10] for k in range(1, 10)]


def _matched(q, cuts, action):
    """Date-keyed Decimal data with exact rates and smaller-arm weights."""
    lo, hi, lag = _BANDS[action]
    groups = defaultdict(lambda: {True: [], False: []})
    for day, v in q.items():
        before = q.get(day - timedelta(days=1))
        if before is None or before == v or day + timedelta(days=7) not in q:
            continue
        band = bisect_left(cuts, v) + 1
        if not lo <= band <= hi:
            continue
        cell = (band, (day.month - 1) // 3) if action != "raw" else None
        groups[cell][v > before].append(q[day + timedelta(days=lag)] > v)
    numer = Fraction(0)
    n = 0
    for directions in groups.values():
        up, down = directions[True], directions[False]
        w = min(len(up), len(down))
        if w:
            n += w
            numer += w * (Fraction(sum(up), len(up)) - Fraction(sum(down), len(down)))
    if not n:
        raise NoMatches("no matched observations")
    return numer / n, n


def _primary(folder, cid, entry, split, actions):
    cuts = _cuts(_canonical(folder, cid, entry, "fit"))
    q = _canonical(folder, cid, entry, split)
    values = {key: _matched(q, cuts, key) for key in actions}
    if split == "final":
        for key, other in (("decay", "memory"), ("specificity", "ordinary")):
            x, n = values["pulse"]
            y, m = values[other]
            values[key] = (x - y, min(n, m))
    return {
        key: dict(positive=value > Fraction(1, 10), estimate=float(value), n=n)
        for key, (value, n) in values.items()
    }


def _agency(folder, cid, entry, split):
    """Independent source representation, parser, calendar and number type."""
    meta = entry[split]
    raw = _checked(Path(folder) / split / (cid + ".agency.csv.gz"), meta["agency"], compressed=True)
    records = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
    start, end = meta["years"]
    first = date(start, 1, 1).toordinal()
    size = date(end + 1, 1, 1).toordinal() - first
    values = [None] * size
    series = set()
    for r in records:
        index = date.fromisoformat(r["time"]).toordinal() - first
        x = Fraction(r["value"])
        if (
            not 0 <= index < size
            or values[index] is not None
            or x < 0
            or r["approval_status"] != "Approved"
            or r["unit_of_measure"] != "ft^3/s"
            or r["parameter_code"] != "00060"
            or r["statistic_id"] != "00003"
            or r["monitoring_location_id"] != "USGS-" + entry["site"]
        ):
            raise ValueError("invalid agency record")
        series.add(r["time_series_id"])
        values[index] = x
    if None in values or len(series) != 1 or not all(series):
        raise ValueError("incomplete or mixed agency series")
    return first, values


def _independent(folder, cid, entry, split, actions):
    _, calibration = _agency(folder, cid, entry, "fit")
    first, flow = _agency(folder, cid, entry, split)
    # For each distinct flow compute its lower empirical rank directly.
    # rank counts strictly smaller values, assigning ties to the lower decile.
    freq = Counter(calibration)
    mapping = {}
    smaller = 0
    for x in sorted(set(flow).union(freq)):
        mapping[x] = min(10, 1 + (10 * smaller) // len(calibration))
        smaller += freq[x]
    outputs = {}
    for key in actions:
        ordinary = key in ("ordinary", "normal_week")
        step = 7 if key in ("memory", "normal_week") else 1
        count = Counter()
        hits = Counter()
        for i in range(1, len(flow) - 7):
            current = flow[i]
            b = mapping[current]
            if (not ordinary and b < 8) or (ordinary and (b < 4 or b > 7)):
                continue
            sign = (current > flow[i - 1]) - (current < flow[i - 1])
            if not sign:
                continue
            month = date.fromordinal(first + i).month
            group = 0 if key == "raw" else 4 * b + (month + 2) // 3
            count[group, sign] += 1
            hits[group, sign] += int(flow[i + step] > current)
        total = 0
        aggregate = Fraction(0)
        for group in {k[0] for k in count}:
            u, d = count[group, 1], count[group, -1]
            if u and d:
                # min(u,d) cancels the smaller denominator in the cross-product.
                aggregate += Fraction(d * hits[group, 1] - u * hits[group, -1], max(u, d))
                total += min(u, d)
        if not total:
            raise NoMatches("no matched agency observations")
        outputs[key] = (aggregate / total, total)
    if split == "final":
        a, b, c = (outputs[k] for k in ("pulse", "memory", "ordinary"))
        outputs.update(
            decay=(a[0] - b[0], min(a[1], b[1])), specificity=(a[0] - c[0], min(a[1], c[1]))
        )
    return {
        k: {"positive": 10 * v.numerator > v.denominator, "estimate": float(v), "n": n}
        for k, (v, n) in outputs.items()
    }


def observe(folder: Path, case_id: str, action: str) -> dict:
    """One purchased measurement. The caller enforces BUDGET across the arm."""
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("choose one registered observation")
    entry = _manifest(folder)[case_id]

    def read(compute):
        try:
            return compute(folder, case_id, entry, "pilot", [action])[action]
        except NoMatches:
            return {"positive": None, "estimate": None, "n": 0}

    actual = read(_primary)
    if actual != read(_independent):
        raise ArithmeticError("pilot calculations disagree")
    return dict(action=action, **actual)


def baseline(folder: Path, case_id: str) -> dict[str, float]:
    """One-probe comparison under exactly the same access budget."""
    early = observe(folder, case_id, "pulse")
    if not early["n"]:
        return dict.fromkeys(ANCHORS, 0.5)
    return {"pulse": 0.75 if early["positive"] else 0.25, "memory": 0.5, "ordinary": 0.5}


def reference(folder: Path, case_id: str) -> dict:
    """Grade with the independent agency-file calculation only."""
    return _independent(
        folder, case_id, _manifest(folder)[case_id], "final", (*ANCHORS, "normal_week")
    )


def holdout(folder: Path, case_id: str) -> dict:
    """Trusted grader only. Never call while any action in this wave is open."""
    result = _primary(
        folder, case_id, _manifest(folder)[case_id], "final", (*ANCHORS, "normal_week")
    )
    if result != reference(folder, case_id):
        raise ArithmeticError("final calculations disagree")
    return result


def _number(x, lo, hi):
    if type(x) not in (float, int) or not lo <= x <= hi:
        raise ValueError("invalid probability or threshold")
    return x


def score(prediction: dict, truth: dict) -> dict:
    """Three mandatory anchors; the investigator's own test cannot dilute them."""
    if not isinstance(prediction, dict) or prediction.keys() != set(ANCHORS):
        raise ValueError("three anchor probabilities required")
    errors = {}
    hits = ties = 0
    for k in ANCHORS:
        p = _number(prediction[k], 0, 1)
        actual = truth[k]["positive"]
        if type(actual) is not bool:
            raise ValueError("unverified event")
        errors[k] = (p - actual) ** 2
        hits += int((p >= 0.5) == actual)
        ties += int(p == 0.5)
    return dict(brier=fmean(errors.values()), hits=hits, ties=ties, by_anchor=errors)


def score_open(prediction: dict, truth: dict) -> dict:
    """Separate, self-chosen falsifier. Freeze before disclosing outcomes."""
    if not isinstance(prediction, dict) or prediction.keys() != {
        "key",
        "relation",
        "threshold",
        "p",
    }:
        raise ValueError("one open contrast required")
    key = prediction["key"]
    op = prediction["relation"]
    if key not in OPEN or op not in ("gt", "lt"):
        raise ValueError("unknown open test")
    threshold = _number(prediction["threshold"], -1, 1)
    p = _number(prediction["p"], 0, 1)
    value = truth[key]["estimate"]
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("unverified open contrast")
    event = value > threshold if op == "gt" else value < threshold
    return dict(brier=(p - event) ** 2, hit=int((p >= 0.5) == event), event=event, estimate=value)
