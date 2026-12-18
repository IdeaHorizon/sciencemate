"""SPARC outer disk transfer. Host-only audit and scoring on frozen public files.

F. Lelli, S. S. McGaugh & J. M. Schombert (2016), AJ 152, 157.
Snapshot https://doi.org/10.5281/zenodo.16284118, CC BY 4.0. Observations
are unchanged. The new design partitions radii and disallows repeated
literature codes across the selected 24 objects. See split-lock.json.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import zipfile
from decimal import Decimal, localcontext
from pathlib import Path

import numpy as np

METHODS = ["flat", "linear", "asymptote"]
BASELINE = "flat"
DESCRIPTION = (
    "SPARC disk-galaxy observed rotation speed v (km/s) vs radius r (kpc). "
    "Split the ordered measurements into successive quarters A,B,C,D by count. "
    "Choose an ordinary least squares form for extrapolation from C into outermost D. "
    "flat fits v=a, linear fits v=a+b*r, asymptote fits v=a+b/r. "
    "Each pilot costs one fit per form on one radial block and scoring on the next "
    "(A to B, then B to C). Fit fresh coefficients on the immediately preceding block only. "
    "Loss is unweighted mean absolute error in km/s, lower is better."
)
_LOCK = "bfb683c26fceef725450b53aee68485348dff17827fd5bcbd824dc23bda0258d"
_ARCHIVE = "Rotmod_LTG.zip"
_TABLE = "SPARC_Lelli2016c.mrt"
_TOL = 1e-8


def _read(folder):
    folder = Path(folder)
    raw = (folder / "split-lock.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != _LOCK:
        raise ValueError("SPARC protocol changed")
    lock = json.loads(raw)
    files = {}
    for name, info in lock["source"]["files"].items():
        data = (folder / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != info["sha256"]:
            raise ValueError("SPARC input changed")
        files[name] = data
    return lock, files


def _index(lock):
    return {"disk_" + obj["galaxy"].replace("-", "_"): obj for obj in lock["order"]}


def _curve(archive, galaxy):
    return archive.read(galaxy + "_rotmod.dat")


def _fit(raw, block):
    """block 1, 2 or 3 denotes the target B, C or D. Parse velocities lazily."""
    records = sorted(
        (float(row.split()[0]), row) for row in raw.splitlines() if row and not row.startswith(b"#")
    )
    n = len(records)
    lo, cut, hi = (n * q // 4 for q in (block - 1, block, block + 1))
    selected = records[lo:hi]
    r = np.array([radius for radius, _ in selected])
    v = np.array([float(row.split()[1]) for _, row in selected])
    split = cut - lo
    ones = np.ones_like(r)
    result = {}
    for key, terms in (("flat", [ones]), ("linear", [ones, r]), ("asymptote", [ones, 1 / r])):
        design = np.column_stack(terms)
        beta, _, rank, _ = np.linalg.lstsq(design[:split], v[:split], rcond=None)
        if rank != len(terms):
            raise ValueError("degenerate disk curve")
        result[key] = float(np.mean(np.abs(design[split:] @ beta - v[split:])))
    return result


def _exact(raw, block):
    """Independent parser, rank-to-block mapping and scalar closed-form regression."""
    pairs = {}
    for line in io.StringIO(raw.decode("ascii")):
        if line.strip() and not line.startswith("#"):
            radius, speed, *_ = line.split()
            r = Decimal(radius)
            if r <= 0 or r in pairs:
                raise ValueError("invalid or repeated radius")
            pairs[r] = speed
    n = len(pairs)
    if n < 16:
        raise ValueError("too few radii")
    train = []
    target = []
    for rank, radius in enumerate(sorted(pairs), 1):
        part = (4 * rank - 1) // n
        if part == block - 1:
            train.append((radius, Decimal(pairs[radius])))
        elif part == block:
            target.append((radius, Decimal(pairs[radius])))
    with localcontext() as arithmetic:
        arithmetic.prec = 48
        result = {}
        for method in ("linear", "asymptote", "flat"):
            x = [1 / r if method == "asymptote" else r for r, _ in train]
            y = [v for _, v in train]
            xbar, ybar = sum(x) / len(train), sum(y) / len(train)
            slope = Decimal(0)
            if method != "flat":
                numerator = sum((a - xbar) * (b - ybar) for a, b in zip(x, y, strict=True))
                slope = numerator / sum((a - xbar) ** 2 for a in x)
            total = Decimal(0)
            for r, v in target:
                feature = 1 / r if method == "asymptote" else r
                total += abs(ybar + slope * (feature - xbar) - v)
            result[method] = float(total / len(target))
    return result


def _checked(raw, block):
    primary = _fit(raw, block)
    comparison = _exact(raw, block)
    for key in METHODS:
        if not math.isfinite(primary[key]) or not math.isclose(
            primary[key], comparison[key], abs_tol=_TOL, rel_tol=0
        ):
            raise ArithmeticError("SPARC estimators disagree")
    return primary


def cases(folder: Path) -> list[dict]:
    """Only the two interior validation blocks may be exposed before the choice."""
    lock, files = _read(folder)
    result = []
    with zipfile.ZipFile(io.BytesIO(files[_ARCHIVE])) as archive:
        for cid, obj in _index(lock).items():
            raw = _curve(archive, obj["galaxy"])
            result.append(
                {
                    "id": cid,
                    "lineage": "sparc_" + "_".join(obj["references"]),
                    "description": f"Disk galaxy {obj['galaxy']}. Predict outer rotation speeds.",
                    "context": {},
                    "pilots": [_checked(raw, 1), _checked(raw, 2)],
                }
            )
    return result


def _one(folder, case_id):
    lock, files = _read(folder)
    with zipfile.ZipFile(io.BytesIO(files[_ARCHIVE])) as archive:
        return _curve(archive, _index(lock)[case_id]["galaxy"])


def holdout(folder: Path, case_id: str) -> dict[str, float]:
    return _checked(_one(folder, case_id), 3)


def reference(folder: Path, case_id: str) -> dict[str, float]:
    return _exact(_one(folder, case_id), 3)


def _selection(files):
    """Rebuild the frozen order using only design variables and source references."""
    contents = files[_TABLE].decode("ascii").splitlines()
    codes = {line.split()[0] for line in contents if " = " in line}
    with zipfile.ZipFile(io.BytesIO(files[_ARCHIVE])) as archive:
        names = {entry.removesuffix("_rotmod.dat") for entry in archive.namelist()}
        refs = {
            line[:11].strip(): set(line.split()[-1].split(","))
            for line in contents
            if line[:11].strip() in names
        }
        if len(refs) != len(names) or len(names) != 175:
            raise ValueError("inconsistent galaxy index")
        selected = []
        seen = set()
        for name in sorted(
            names, key=lambda g: hashlib.sha256(("SPARC/v1/" + g).encode()).digest()
        ):
            if not refs[name] <= codes or not refs[name].isdisjoint(seen):
                continue
            radii = [
                Decimal(row.split()[0].decode("ascii"))
                for row in _curve(archive, name).splitlines()
                if row.strip() and not row.startswith(b"#")
            ]
            if len(radii) >= 16 and len(set(radii)) == len(radii) and min(radii) > 0:
                seen.update(refs[name])
                selected.append(
                    {"galaxy": name, "rows": len(radii), "references": sorted(refs[name])}
                )
    return selected


def verify(folder: Path) -> dict:
    """Host-only exhaustive check. Return a summary free of observed performance."""
    lock, files = _read(folder)
    if _selection(files) != lock["order"]:
        raise ValueError("unreproducible project selection")
    public = cases(folder)
    for case in public:
        holdout(folder, case["id"])
    return {
        "protocol": lock["protocol"],
        "lock_sha256": _LOCK,
        "catalog_galaxies": 175,
        "galaxies": len(public),
        "unique_reference_codes": len(lock["references"]),
        "selected_rows": sum(obj["rows"] for obj in lock["order"]),
        "block_sizes": [
            sum(obj["rows"] * (q + 1) // 4 - obj["rows"] * q // 4 for obj in lock["order"])
            for q in range(4)
        ],
        "verified_pilot_mae": len(public) * len(METHODS) * 2,
        "verified_final_mae": len(public) * len(METHODS),
        "abs_tolerance_km_s": _TOL,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--verify", action="store_true", required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.folder), indent=2))
