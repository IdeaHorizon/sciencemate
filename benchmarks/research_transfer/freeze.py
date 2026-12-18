"""Review the actual two learning runs. Do not transfer historical estimates or causal claims."""

import argparse
import json
import os
from pathlib import Path

from core.learning_review import decide_change
from core.research_learning import Notebook, digest

from .ocean import CONDITIONS, TASKS, TOPIC, correct, load, oracle, save, state_for


def freeze(folder, data, name, approval):
    folder = folder.resolve()
    project = folder / f"{name}-0"
    if (project / "approved.json").exists():
        raise ValueError("already frozen")
    source = json.loads((project / "result.json").read_text())
    (review,) = json.loads((project / "review.json").read_text())["pending"]
    if approval != review["approval_digest"]:
        raise ValueError("approval does not match reviewed material")
    state = state_for(folder, f"{name}-0")
    book = Notebook(state)
    if not source["passed"] or source["project"] != state.project_id:
        raise ValueError("source is not eligible")
    train, metadata = load(data, TASKS[name])
    if metadata["flags"]["1"] != "good_data" or not correct(
        source["answer"], oracle(train, TASKS[name])
    ):
        raise ValueError("independent verification failed")
    # Check dictionary compatibility without consulting any held-out estimator or labels.
    _, second = load(data, TASKS["pilot"])
    if second["flags"] != metadata["flags"]:
        raise ValueError("different flag dictionary")
    observed = [r for r in source["traces"] if r["tool"] == "estimate"][-1]
    plan = observed["inputs"]
    if (
        plan["qc_codes"] != [1]
        or plan["pairing"] != "elapsed"
        or plan["anomaly"] != "month_of_year"
    ):
        raise ValueError("method mismatch")
    # Do not transfer the model suggestion itself, even if it is plausible.
    # Approve only the checked, redacted procedural projection, derived from the execution.
    decide_change(state, review["id"], expected=approval, actor="evaluation-owner", accept=False)
    if name == "A":
        finding = (
            f"PMEL hourly TEMP, matching QC dictionary: flag {plan['qc_codes'][0]} means "
            f"{metadata['flags']['1']}. For actual elapsed days the tested pairing option was "
            f"{plan['pairing']}. A count of valid daily values is not the count of lag pairs. "
            "Do not transfer the previous threshold, depth, lag or estimate."
        )
    else:
        finding = (
            f"A separately checked PMEL period used anomaly={plan['anomaly']} for "
            "the pooled calendar-month daily climatology. Gaps mean a row shift can pair "
            "the wrong dates. No interpolation. Not applicable to year-specific anomalies "
            "or another flag dictionary. A correlation alone does not establish causality."
        )
    result = book.revise(
        TOPIC,
        name,
        expected=0,
        finding=finding,
        conditions=CONDITIONS,
        direction="supports",
        source=digest(observed),
        kind="method",
    )
    save(
        project / "approved.json",
        dict(
            **result,
            text=finding,
            source=digest(observed),
            raw_suggestion="rejected",
            reason="the experiment transfers only independently verified procedure fields",
            projection="reviewer-defined template over verified inputs; prior estimates excluded",
            actor="evaluation-owner",
            reviewed=approval,
        ),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("task", choices=("A", "B"))
    parser.add_argument("--approval", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(args.output.resolve() / "home"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(args.output.resolve() / "projects"),
        HARNESS_FRAMEWORK_ORG_HOME=str(args.output.resolve() / "org"),
    )
    freeze(args.output, args.data, args.task, args.approval)
