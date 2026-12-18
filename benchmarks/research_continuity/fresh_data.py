"""Sixteen new USGS sites for geographic transfer of hydro-direction-v1.

The caller enforces the observation budget and withholds raw/ and final/.
The original 24 projects are external to this module. The two most recent
cohorts share calendar dates, so this is not a forward-in-time transfer test.
"""

from __future__ import annotations

import json
from pathlib import Path

from . import real_data as base

VERSION = "hydro-direction-fresh-v1"
ACTIONS = base.ACTIONS
ANCHORS = base.ANCHORS
BUDGET = base.BUDGET
DESCRIPTION = base.DESCRIPTION
OPEN = base.OPEN
score = base.score
score_open = base.score_open
_PROTOCOL = "62f02e25973617f31f4ecad8ac8649b333634cb7640847f11738f7e2574a79d2"
_MANIFEST = "4273ff12cdbd1519c96b327d9663a2e8e0d06a0a4e669313e916fafb6daee320"
_SOURCES = "866798f273ef6b4462775e828459e668fd6eefd67b94a82fa339020b483abf7a"


def _manifest(folder):
    plan = json.loads(base._checked(Path(folder) / "protocol.json", _PROTOCOL))
    entries = json.loads(base._checked(Path(folder) / "manifest.json", _MANIFEST))
    sites = {entry["site"] for entry in entries.values()}
    if (
        list(entries) != [f"new{i:02}" for i in range(1, 17)]
        or len(sites) != len(entries)
        or sites.intersection(plan["excluded"] + plan["prior_sites"])
    ):
        raise ValueError("invalid fresh station selection")
    return entries


def cases(folder: Path) -> list[dict]:
    """Match the original prompt and transfer context using fit-only measurements."""
    result = []
    for cid, entry in _manifest(folder).items():
        flash, season = base._traits(base._canonical(folder, cid, entry, "fit"))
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


def observe(folder: Path, case_id: str, action: str) -> dict:
    """Return exactly one purchased observation from 2020–21."""
    if not isinstance(action, str) or action not in ACTIONS:
        raise ValueError("choose one registered observation")
    entry = _manifest(folder)[case_id]
    result = base._primary(folder, case_id, entry, "pilot", [action])
    if result != base._independent(folder, case_id, entry, "pilot", [action]):
        raise ArithmeticError("pilot calculations disagree")
    return dict(action=action, **result[action])


def baseline(folder: Path, case_id: str) -> dict[str, float]:
    early = observe(folder, case_id, "pulse")
    return {"pulse": 0.75 if early["positive"] else 0.25, "memory": 0.5, "ordinary": 0.5}


def reference(folder: Path, case_id: str) -> dict:
    """Independent implementation on the agency representation, grader only."""
    return base._independent(
        folder, case_id, _manifest(folder)[case_id], "final", (*ANCHORS, "normal_week")
    )


def holdout(folder: Path, case_id: str) -> dict:
    """Trusted grader only. Freeze all predictions before calling."""
    result = base._primary(
        folder, case_id, _manifest(folder)[case_id], "final", (*ANCHORS, "normal_week")
    )
    if result != reference(folder, case_id):
        raise ArithmeticError("final calculations disagree")
    return result
