"""Select a spectral extrapolator using two low-speed wind-tunnel pilots.

Brooks, Pope & Marcolini (1989), Airfoil Self-Noise, UCI ML Repository,
https://doi.org/10.24432/C5VW2C (CC BY 4.0). Rows are grouped into disjoint
frequency sweeps. The measurements are unchanged. See split-lock.json for
source hashes, case order and estimand. No download, model or fitting at import.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import zipfile
from collections import defaultdict
from decimal import Decimal, localcontext
from pathlib import Path

import numpy as np

METHODS = ["slope", "curve", "rolloff"]
BASELINE = "slope"
DESCRIPTION = (
    "NACA 0012 wind-tunnel spectra. Select one regression form to extrapolate scaled sound "
    "pressure level (dB) to the three highest frequencies of each faster sweep (55.5 and "
    "71.3 m/s). Each sweep fits fresh ordinary least squares on its lower-frequency bins. "
    "x is log frequency centred at the training median of log frequency. slope fits a line, "
    "curve a quadratic, rolloff two continuous lines joined at x=0 with free slopes. "
    "Loss is mean of the two sweep RMSEs in dB, lower is better. Each available pilot costs "
    "one separate slower sweep (31.7 then 39.6 m/s) and three fits with the same split."
)
_LOCK = "a249c8f92b41de6768614d2ef81db98cb451e43926e96627a04b3e07c457beec"
_PILOT = (31.7, 39.6)
_FINAL = (55.5, 71.3)
_TOL = 1e-8


def _read(folder: Path):
    """Refuse drift in data or predeclared protocol, even when a path is reused."""
    folder = Path(folder)
    frozen = (folder / "split-lock.json").read_bytes()
    if hashlib.sha256(frozen).hexdigest() != _LOCK:
        raise ValueError("protocol changed")
    lock = json.loads(frozen)
    data = lock["dataset"]
    archive = (folder / "airfoil.zip").read_bytes()
    if hashlib.sha256(archive).hexdigest() != data["archive_sha256"]:
        raise ValueError("archive changed")
    with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
        values = zipped.read(data["member"])
    if hashlib.sha256(values).hexdigest() != data["member_sha256"]:
        raise ValueError("source changed")
    return lock, values


def _ids(lock):
    return {
        f"foil_{round(chord * 10000):04d}_{round(angle * 10):03d}": (chord, angle)
        for chord, angle in lock["order_chord_m_angle_deg"]
    }


def _sweeps(raw, speeds):
    """Only parse response values at requested speeds. No scores are cached."""
    groups = defaultdict(list)
    for record in raw.splitlines():
        f, angle, chord, velocity, _, y = record.split()
        speed = float(velocity)
        if speed in speeds:
            groups[float(chord), float(angle), speed].append((int(f), float(y)))
    return groups


def _predict(rows):
    ordered = sorted(rows)
    if len(ordered) < 7 or len({x for x, _ in ordered}) != len(ordered):
        raise ValueError("incomplete or repeated frequencies")
    f, y = np.array(ordered, dtype=float).T
    x = np.log(f)
    x = x - np.median(x[:-3])
    results = {}
    for method in METHODS:
        columns = [np.ones_like(x), x]
        if method == "curve":
            columns.append(x**2)
        elif method == "rolloff":
            columns.append(np.maximum(0.0, x))
        design = np.column_stack(columns)
        beta, _, rank, _ = np.linalg.lstsq(design[:-3], y[:-3], rcond=None)
        if rank != len(columns):
            raise ValueError("rank-deficient spectral fit")
        residual = design[-3:] @ beta - y[-3:]
        results[method] = float(np.sqrt(np.mean(residual**2)))
    return results


def _linear_system(matrix):
    """Pivoted Decimal elimination on a tiny augmented normal-equation system."""
    width = len(matrix)
    for i in range(width):
        best = max(range(i, width), key=lambda k: abs(matrix[k][i]))
        matrix[i], matrix[best] = matrix[best], matrix[i]
        pivot = matrix[i][i]
        if not pivot:
            raise ValueError("reference fit is singular")
        matrix[i] = [v / pivot for v in matrix[i]]
        for j in range(width):
            if i != j:
                k = matrix[j][i]
                matrix[j] = [x - k * y for x, y in zip(matrix[j], matrix[i], strict=True)]
    return [row[-1] for row in matrix]


def _independent_curve(data):
    """Rebuild holdout by frequency key, not array position. Never call NumPy."""
    reserved = set(sorted(data, reverse=True)[:3])
    fit = sorted(data.keys() - reserved)
    centre = (fit[(len(fit) - 1) // 2].ln() + fit[len(fit) // 2].ln()) / 2
    result = {}
    for method in ("slope", "curve", "rolloff"):

        def vector(freq, name=method):
            # Use uncentred base-10 logs and a left hinge, spanning the same spaces.
            t = freq.log10()
            if name == "rolloff":
                return [Decimal(1), t, max(Decimal(0), centre / Decimal(10).ln() - t)]
            return [Decimal(1), t, t * t] if name == "curve" else [Decimal(1), t]

        table = [vector(f) + [data[f]] for f in fit]
        columns = tuple(zip(*table, strict=True))
        equations = [
            [sum(a * b for a, b in zip(left, right, strict=True)) for right in columns]
            for left in columns[:-1]
        ]
        beta = _linear_system(equations)
        errors = []
        for f in reserved:
            estimate = sum(w * v for w, v in zip(beta, vector(f), strict=True))
            errors.append((estimate - data[f]) ** 2)
        result[method] = (sum(errors) / len(errors)).sqrt()
    return result


def _independent(raw, geometry, speeds):
    request = {Decimal(str(v)): {} for v in speeds}
    chord, angle = map(lambda n: Decimal(str(n)), geometry)
    with localcontext() as arithmetic:
        arithmetic.prec = 48
        records = csv.reader(io.StringIO(raw.decode("ascii")), delimiter="\t", strict=True)
        for f, a, c, v, _, y in records:
            speed = Decimal(v)
            if speed not in request or Decimal(c) != chord or Decimal(a) != angle:
                continue
            hz = Decimal(f)
            if hz in request[speed]:
                raise ValueError("non-unique measurement")
            request[speed][hz] = Decimal(y)
        return [_independent_curve(points) for points in request.values()]


def _checked(raw, geometry, speeds, groups):
    check = _independent(raw, geometry, speeds)
    scores = []
    for speed, reference_scores in zip(speeds, check, strict=True):
        result = _predict(groups[(*geometry, speed)])
        for name in METHODS:
            if not math.isclose(
                result[name], float(reference_scores[name]), rel_tol=0, abs_tol=_TOL
            ):
                raise ArithmeticError("independent spectrum check failed")
        scores.append(result)
    return scores


def cases(folder: Path) -> list[dict]:
    """Public information and two pilot scores only, ordered before any fitting."""
    lock, raw = _read(folder)
    pilots = _sweeps(raw, _PILOT)
    result = []
    for cid, geometry in _ids(lock).items():
        chord, angle = geometry
        result.append(
            dict(
                id=cid,
                lineage=f"naca0012_chord_{round(chord * 10000):04d}",
                description=(
                    f"NACA 0012 blade, chord {chord:g} m, angle of attack {angle:g} deg. "
                    "Transfer the spectral fit to faster free-stream speeds."
                ),
                context={"incidence": "zero" if angle == 0 else "inclined"},
                pilots=_checked(raw, geometry, _PILOT, pilots),
            )
        )
    return result


def holdout(folder: Path, case_id: str) -> dict[str, float]:
    """Request the host scores only after freezing the model's final choice."""
    lock, raw = _read(folder)
    geometry = _ids(lock)[case_id]
    scores = _checked(raw, geometry, _FINAL, _sweeps(raw, _FINAL))
    return {k: math.fsum(row[k] for row in scores) / len(scores) for k in METHODS}


def reference(folder: Path, case_id: str) -> dict[str, float]:
    """Independently parse, fit and score the two faster spectra."""
    lock, raw = _read(folder)
    rows = _independent(raw, _ids(lock)[case_id], (55.5, 71.3))
    return {k: float((rows[0][k] + rows[1][k]) / 2) for k in METHODS}


def verify(folder: Path) -> dict:
    """Recompute all scores privately. Export design and consistency checks only."""
    lock, raw = _read(folder)
    groups = defaultdict(set)
    angles = defaultdict(set)
    for row in raw.splitlines():
        f, a, c, v, _, _ = row.split()
        key = float(c), float(a), float(v)
        groups[key].add(int(f))
        angles[float(c), float(a)].add(float(v))
    if sum(map(len, groups.values())) != lock["dataset"]["rows"]:
        raise ValueError("missing or duplicate observation")
    eligible = defaultdict(set)
    for (chord, angle), speeds in angles.items():
        if speeds == set(_PILOT + _FINAL):
            eligible[chord].add(angle)
    selected = {(c, a) for c, values in eligible.items() for a in (0, max(values))}
    ids = _ids(lock)
    if len(ids) != 12 or set(ids.values()) != selected:
        raise ValueError("geometry selection does not match protocol")
    inventory = []
    for case in cases(folder):
        cid = case["id"]
        geometry = ids[cid]
        result = holdout(folder, cid)
        expected = reference(folder, cid)
        if any(not math.isclose(result[k], expected[k], rel_tol=0, abs_tol=_TOL) for k in METHODS):
            raise ArithmeticError("aggregate comparison failed")
        inventory.append(
            {
                "id": cid,
                "lineage": case["lineage"],
                "chord_m": geometry[0],
                "angle_deg": geometry[1],
                "pilot_bins": [len(groups[(*geometry, v)]) for v in _PILOT],
                "holdout_bins": [len(groups[(*geometry, v)]) for v in _FINAL],
            }
        )
    return {
        "protocol": lock["protocol"],
        "lock_sha256": _LOCK,
        "dataset": lock["dataset"],
        "source_sweeps": len(groups),
        "selected_rows": sum(sum(i["pilot_bins"] + i["holdout_bins"]) for i in inventory),
        "chord_clusters": len(eligible),
        "selected_sweeps": len(inventory) * len(_PILOT + _FINAL),
        "pilot_m_s": _PILOT,
        "holdout_m_s": _FINAL,
        "reserved_bins_per_sweep": 3,
        "verified_rmse": len(inventory) * len(_PILOT + _FINAL) * len(METHODS),
        "verified_aggregate": len(inventory) * len(METHODS),
        "abs_tolerance_db": _TOL,
        "cases": inventory,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--verify", action="store_true", required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.folder), indent=2))
