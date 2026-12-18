"""Deterministic, real-data test of project method promotion and authorized transfer.

python -m benchmarks.research_transfer.skill_study --inputs DIR --output NEW_DIR

No LLM calls. The skill contains a declarative recipe interpreted by a trusted,
restricted evaluator. It never executes candidate code. Its comparator drops one
constraint (concurrent measurements). This isolates the cost of that omission.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import fmean

import netCDF4
import numpy as np
import pandas as pd

HASHES = {
    "keo": "70ef4583f6808f4ba984d7982f8bc9ff9a51b2ec58d6c98213c7046ad560ac80",
    "papa": "000e94c10a2a8daf09b29d93ab53888b3a46094ac348f666ef789bcc81f0acc4",
}
# Station, inclusive UTC day, exclusive UTC day, lower sensor depth in m, daily quorum.
# Univariate quarterly completeness inspected before selecting windows. No changes
# to the candidate or suite based on holdout estimates. The upper sensor is at 1 m.
SUITES = {
    "source": [
        ("positive", "papa", "2023-01-01", "2023-03-01", 20, 3),
        ("negative", "papa", "2023-03-01", "2023-04-01", 8, 3),
        ("boundary", "papa", "2023-04-01", "2023-04-02", 10, 4),
        ("transfer", "papa", "2023-07-01", "2023-09-01", 5, 3),
        ("transfer", "keo", "2022-04-01", "2022-04-21", 35, 3),
    ],
    "recipient": [
        ("positive", "papa", "2024-01-01", "2024-02-29", 5, 3),
        ("negative", "papa", "2024-03-01", "2024-04-01", 8, 3),
        ("boundary", "papa", "2024-02-29", "2024-03-01", 10, 4),
        ("transfer", "papa", "2024-04-01", "2024-07-01", 20, 3),
        ("transfer", "keo", "2022-04-21", "2022-05-21", 5, 3),
    ],
    "holdout": [
        ("test", "papa", "2024-07-01", "2024-10-01", 20, 3),
        ("test", "papa", "2024-10-01", "2025-01-01", 10, 2),
        ("test", "papa", "2025-01-01", "2025-04-01", 5, 3),
        ("test", "papa", "2025-04-01", "2025-07-01", 20, 4),
        ("test", "papa", "2025-07-01", "2025-10-01", 10, 3),
        ("test", "papa", "2025-10-01", "2026-01-01", 5, 2),
    ],
}


def recipe(alignment="concurrent"):
    policy = {
        "hours_utc": [0, 6, 12, 18],
        "qc": 1,
        "alignment": alignment,
        "aggregate": "equal_day",
    }
    return {
        "name": "paired-temperature-profile",
        "description": "Compute daily vertical temperature contrasts with a minimum sample count.",
        "applies_to_nodes": ["experiment"],
        "contract": {
            "intent": "Estimate mean vertical temperature contrast",
            "inputs": ["UTC hourly temperature and QC", "depth", "daily quorum", "window"],
            "outputs": ["eligible days", "mean Celsius contrast or insufficient data"],
            "checks": ["alignment", "quality", "quorum", "equal day weighting"],
        },
        "body_markdown": (
            "Use finite 1 m and requested deeper temperature observations. Apply the policy "
            "below. Enforce the requested daily quorum after filtering and alignment. "
            "Subtract the deeper daily mean from the shallow daily mean. Abstain if no "
            "days qualify. Do not interpolate.\n" + json.dumps(policy, sort_keys=True)
        ),
    }


def require(value, reason):
    if not value:
        raise RuntimeError(str(reason))


def oracle(paths, spec):
    """Independent scalar reference. Decode time, pair depths, then average differences."""
    station, start, stop, depth, quorum = spec
    by_day = defaultdict(list)
    with netCDF4.Dataset(paths[station]) as ds:
        time = ds["TIME"]
        first, end = netCDF4.date2num(
            [datetime.fromisoformat(start), datetime.fromisoformat(stop)], time.units
        )
        positions = np.flatnonzero((time[:] >= first) & (time[:] < end))
        require(len(positions) == int((end - first) * 24), "incomplete source time axis")
        depths = list(ds["DEPTH"][:])
        sensors = [depths.index(1), depths.index(depth)]
        samples = ds["TEMP"][positions, sensors, 0, 0]
        flags = ds["TEMP_QC"][positions, sensors, 0, 0]
        stamps = netCDF4.num2date(time[positions], time.units)
        for ts, pair, quality in zip(stamps, samples, flags):
            if ts.hour % 6 != 0 or ts.minute or ts.second:
                continue
            if np.ma.is_masked(pair) or np.ma.is_masked(quality):
                continue
            if all(int(q) == 1 for q in quality) and np.isfinite(pair).all():
                by_day[(ts.year, ts.month, ts.day)].append(float(pair[0]) - float(pair[1]))
    daily = [fmean(values) for values in by_day.values() if len(values) >= quorum]
    return {"days": len(daily), "contrast_C": round(fmean(daily), 8) if daily else None}


def measure(paths, spec, body):
    """Restricted interpreter reads the loaded policy. Receives no oracle outputs."""
    policy = json.loads(body.splitlines()[-1])
    require(policy["aggregate"] == "equal_day", "unsupported weights")
    station, start, stop, depth, quorum = spec
    with netCDF4.Dataset(paths[station]) as ds:
        require(ds["TIME"].units.startswith("days since 1950-01-01T00:00:00"), "time origin")
        hours = np.rint(np.asarray(ds["TIME"][:]) * 24).astype("int64")
        index = pd.to_datetime(hours, unit="h", origin="1950-01-01")
        select = (index >= start) & (index < stop) & index.hour.isin(policy["hours_utc"])
        sensors = np.isin(ds["DEPTH"][:], [1, depth])
        values = ds["TEMP"][select, sensors, 0, 0].astype("float64").filled(np.nan)
        flags = ds["TEMP_QC"][select, sensors, 0, 0].filled(-1)
    frame = pd.DataFrame(
        np.where(np.isfinite(values) & (flags == policy["qc"]), values, np.nan),
        index=index[select],
        columns=["upper", "lower"],
    )
    if policy["alignment"] == "concurrent":
        frame = frame.dropna(how="any")
    else:
        require(policy["alignment"] == "independent", "unsupported alignment")
    grouped = frame.groupby(frame.index.normalize())
    valid = grouped.mean().loc[grouped.count().min(axis=1) >= quorum]
    mean = (valid.upper - valid.lower).mean()
    return {"days": len(valid), "contrast_C": round(float(mean), 8) if len(valid) else None}


def check_windows():
    used = set()
    for cases in SUITES.values():
        for _, station, start, stop, *_ in cases:
            day = date.fromisoformat(start)
            require(day.year >= {"keo": 2021, "papa": 2023}[station], "overlap with model")
            while day < date.fromisoformat(stop):
                require((station, day) not in used, "overlap within study")
                used.add((station, day))
                day += timedelta(days=1)


def exercise(paths, output):
    from core import skill_governance as methods
    from core.bootstrap import bootstrap
    from core.skill_registry import render_skills
    from core.state import State
    from core.tool_registry import execute

    bootstrap()

    def state(project):
        st = State.new("experiment", output / "runs", project_id=project, tenant_id="study")
        st.actor_id = "study-owner"
        st.hook_state["node_inputs"] = {"task": "Compute daily vertical temperature contrasts"}
        return st

    def call(st, tool, **params):
        return asyncio.run(execute(tool, st, **params))

    def load(st):
        return call(st, "load_skill", name=recipe()["name"])

    def draft(st, method):
        proposal = call(
            st,
            "propose",
            proposal_type="skill_candidate",
            target_entity="skill",
            target_id=method["name"],
            proposed_action="propose",
            reasoning="Test reusable vertical temperature contrasts",
            extra={"skill": method},
        )
        require(proposal["status"] == "success", proposal)
        decision = call(
            st,
            "resolve_proposal",
            proposal_id=proposal["proposal_id"],
            decision="accepted",
            reasoning="Save for independent verification only",
        )
        require(
            decision["status"] == "success" and not decision["side_effect"]["enabled"], decision
        )
        return decision["side_effect"]["revision"]

    def checker(case, skill):
        require(set(case) == {"input"}, "unexpected checker data")
        return measure(paths, case["input"], skill["body_markdown"])

    def blocked(st, rev):
        try:
            methods.activate_candidate(st, rev, expected_head=None, actor_id=st.actor_id)
        except ValueError as exc:
            require(str(exc) == "not_verified", exc)
            return str(exc)
        raise RuntimeError("premature activation")

    record = {"design": "fixed declarative interpreter, not an LLM evaluation", "inputs": HASHES}
    portable = None
    for project in ("source", "recipient"):
        st = state(project)
        require(load(st)["status"] == "error", "ambient skills")
        cases = [
            {
                "kind": kind,
                "input": spec,
                "project_family": spec[0],
                "batch": spec[1],
                "expected": oracle(paths, spec),
            }
            for kind, *spec in SUITES[project]
        ]
        require(cases[1]["expected"]["days"] == 0, "invalid negative")
        require(cases[2]["expected"]["days"] == 1, "invalid boundary")
        require(all(r["expected"]["days"] > 0 for r in cases[3:]), "empty transfer window")
        suite = {"cases": cases, "checker_id": "pmel-depth-pairs@1", "check": checker}
        if project == "source":
            wrong = draft(st, recipe("independent"))
            report = methods.verify_candidate(st, wrong, **suite)
            require(not report["passed"], "negative control unexpectedly qualified")
            record["negative_control"] = {"verification": report, "activation": blocked(st, wrong)}
            candidate = recipe()
        else:
            require(portable["requires_revalidation"], "unexpected transfer authorization")
            candidate = portable["skill"]
            require(methods.digest(candidate) == portable["digest"], "transfer altered")
        rev = draft(st, candidate)
        denial = blocked(st, rev)
        verified = methods.verify_candidate(st, rev, **suite)
        require(verified["passed"], verified)
        methods.activate_candidate(st, rev, expected_head=None, actor_id=st.actor_id)
        require(load(st)["status"] == "error", "existing snapshot changed")
        fresh = state(project)
        require(
            candidate["name"] in render_skills([], node_type="experiment", state=fresh),
            "missing recommendation",
        )
        acquired = load(fresh)
        require(acquired["revision"] == rev and acquired["origin"] == "method", acquired)
        record[project] = {
            "cases": cases,
            "verification": verified,
            "activation_before_verification": denial,
            "loaded_revision": rev,
            "run_id": fresh.run_id,
            "frozen_run_excluded": True,
        }
        if project == "source":
            portable = methods.export_method(
                st,
                rev,
                actor_id=st.actor_id,
                redacted=candidate,
                expected_digest=methods.digest(candidate),
            )
            (output / "export.json").write_text(json.dumps(portable, indent=2) + "\n")
            portable = json.loads((output / "export.json").read_text())

    results = []
    for _, *spec in SUITES["holdout"]:
        actual = measure(paths, spec, acquired["body_markdown"])
        comparator = measure(paths, spec, recipe("independent")["body_markdown"])
        expected = oracle(paths, spec)
        results.append(
            {
                "input": spec,
                "oracle": expected,
                "loaded_method": actual,
                "control": comparator,
                "method_match": actual == expected,
                "control_match": comparator == expected,
            }
        )
    record["holdout"] = results

    def allowed(quality=None):
        fresh.hook_state["skill_conditions"] = {"quality": quality} if quality else {}
        return load(fresh)["status"] == "success"

    methods.restrict_candidate(
        st,
        rev,
        actor_id=st.actor_id,
        condition={"quality": "mixed"},
        reason="Acceptance only supported for strict quality",
    )
    statuses = {"unknown": allowed(), "mixed": allowed("mixed"), "strict": allowed("strict")}
    methods.restrict_candidate(st, rev, actor_id=st.actor_id, condition={}, reason="End of study")
    statuses["frozen_after_withdrawal"] = allowed("strict")
    statuses["new_after_withdrawal"] = load(state("recipient"))["status"] == "success"
    record["load_allowed"] = statuses
    (output / "results.json").write_text(json.dumps(record, indent=2) + "\n")
    require(
        statuses
        == {
            "unknown": False,
            "mixed": False,
            "strict": True,
            "frozen_after_withdrawal": False,
            "new_after_withdrawal": False,
        },
        statuses,
    )
    require(all(r["method_match"] for r in results), results)
    print(
        f"{len(results)} held out. Matches with method = {sum(r['method_match'] for r in results)}"
        f", with independent-depth comparator = {sum(r['control_match'] for r in results)}."
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--inputs", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    check_windows()
    paths = {name: args.inputs / f"{name}-hourly.nc" for name in HASHES}
    for name, path in paths.items():
        require(hashlib.sha256(path.read_bytes()).hexdigest() == HASHES[name], "source hash")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(output / "home"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(output / "projects"),
        HARNESS_FRAMEWORK_ORG_HOME=str(output / "org"),
    )
    (output / "design.json").write_text(
        json.dumps(
            {
                "inputs": HASHES,
                "suites": SUITES,
                "method": recipe(),
                "control": recipe("independent"),
                "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            },
            indent=2,
        )
        + "\n"
    )
    exercise(paths, output)


if __name__ == "__main__":
    main()
