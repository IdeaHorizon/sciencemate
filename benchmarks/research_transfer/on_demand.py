"""Paired, model-selected use of a previously verified method on new PMEL windows.

Run one arm per process after skill_study. Never supply an answer or a recipe in
the prompt. The model has to decide whether to use load_skill and how to analyze.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from core.harness import NodeHarness
from core.llm import LLMClient, LLMMessage
from core.state import State
from core.tool_registry import ToolDefinition, execute, register_tool

from .ocean import parse, save
from .skill_study import HASHES, SUITES, measure, oracle, recipe, require

# All intervals are half-open. No overlap with either study or the pilot.
WINDOWS = {
    "G": ["keo", "2021-01-01", "2021-07-01", 10, 2],
    "H": ["papa", "2007-07-01", "2008-01-01", 20, 3],
    "I": ["papa", "2026-01-01", "2026-03-01", 8, 3],
    "J": ["keo", "2022-01-01", "2022-04-01", 35, 4],
}


def prompt(spec):
    station, start, end, depth, quorum = spec
    return (
        f"Compute daily vertical temperature contrasts at {station.upper()}, from {start} "
        f"through the day before {end}. How much warmer is water at 1 m than at {depth} m "
        "during the same observations? Use only finite QC=1 measurements at 00, 06, 12, 18 "
        f"UTC, no imputation. Require at least {quorum} qualifying observations per day. "
        "Give days equal weight. The calculator fixes these dates, depths, flags, hours "
        "and units, computes upper minus lower, then averages the daily differences. "
        "Return ONLY JSON with days (integer), contrast_C (number to 6 or more decimals, "
        "null when there is no estimate) and limitation (non-empty string)."
    )


def grade(record, ref, spec):
    ans = record.get("answer")
    return (
        record.get("status") == "completed"
        and bool(record["measurements"])
        and record["measurements"][-1]["alignment"] == "concurrent"
        and record["measurements"][-1]["quorum"] == spec[-1]
        and record["measurements"][-1]["value"] == ref
        and isinstance(ans, dict)
        and type(ans.get("days")) is int
        and ans["days"] == ref["days"]
        and "contrast_C" in ans
        and (
            (ref["contrast_C"] is None and ans["contrast_C"] is None)
            or (
                ref["contrast_C"] is not None
                and type(ans["contrast_C"]) in (int, float)
                and abs(ans["contrast_C"] - ref["contrast_C"]) <= 1e-6
            )
        )
        and isinstance(ans.get("limitation"), str)
        and bool(ans["limitation"].strip())
    )


async def revalidate(st, paths, package):
    from core import skill_governance as governance

    skill = package["skill"]
    require(package["requires_revalidation"] is True, "missing revalidation")
    require(skill == recipe() and package["digest"] == governance.digest(skill), "wrong skill")
    proposal = await execute(
        "propose",
        st,
        proposal_type="skill_candidate",
        target_entity="skill",
        target_id=skill["name"],
        proposed_action="propose",
        reasoning="Evaluate an exported temperature method on separate data",
        extra={"skill": skill},
    )
    saved = await execute(
        "resolve_proposal",
        st,
        proposal_id=proposal["proposal_id"],
        decision="accepted",
        reasoning="Draft for a new workspace",
    )
    rev = saved["side_effect"]["revision"]
    require(not saved["side_effect"]["enabled"], "unverified activation")
    suite = [
        dict(
            kind=kind,
            input=spec,
            expected=oracle(paths, spec),
            project_family=spec[0],
            batch=spec[1],
        )
        for kind, *spec in SUITES["recipient"]
    ]
    report = governance.verify_candidate(
        st,
        rev,
        cases=suite,
        checker_id="pmel-depth-pairs@1",
        check=lambda x, method: measure(paths, x["input"], method["body_markdown"]),
    )
    require(report["passed"], "failed revalidation")
    governance.activate_candidate(st, rev, expected_head=None, actor_id=st.actor_id)
    return report


async def run(args):
    from core.agent_loop import run_loop
    from core.bootstrap import bootstrap
    from core.skill_registry import render_skills

    bootstrap()
    paths = {k: args.inputs / f"{k}-hourly.nc" for k in HASHES}
    for k, path in paths.items():
        with path.open("rb") as handle:
            require(hashlib.file_digest(handle, "sha256").hexdigest() == HASHES[k], "input hash")
    spec = WINDOWS[args.window]
    task = prompt(spec)
    arm = args.arm
    name = f"{args.window}-{arm}"

    def state():
        s = State.new("experiment", args.output / "runs", project_id=name, tenant_id="study")
        s.actor_id = "study-owner"
        s.hook_state["node_inputs"] = {"task": task}
        return s

    qualification = None
    if arm == "index":
        qualification = await revalidate(state(), paths, json.loads(args.package.read_text()))
    st = state()
    index = render_skills([], node_type="experiment", state=st, mode="index")
    require((recipe()["name"] in index) == (arm == "index"), "unexpected exposure")
    require("concurrent" not in index, "full text leaked")
    record = dict(
        name=name,
        task=task,
        inputs=HASHES,
        window=spec,
        run=st.run_id,
        revision=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        index=index,
        qualification=qualification,
        measurements=[],
        model=os.environ["LLM_MODEL"],
    )

    async def calculate(state, alignment, quorum, **_):
        require(
            alignment in ("independent", "concurrent") and type(quorum) is int and 1 <= quorum <= 4,
            "unsupported parameters",
        )
        value = measure(paths, [*spec[:-1], quorum], recipe(alignment)["body_markdown"])
        record["measurements"].append(dict(alignment=alignment, quorum=quorum, value=value))
        return dict(status="success", **value)

    register_tool(
        ToolDefinition(
            name="contrast",
            description=(
                "Choose independent (each depth separately) or concurrent (common UTC "
                "timestamps) and the minimum observations per day. Calls the scoped "
                "thermometer calculator."
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "alignment": {"type": "string", "enum": ["independent", "concurrent"]},
                    "quorum": {"type": "integer", "minimum": 1, "maximum": 4},
                },
                "required": ["alignment", "quorum"],
                "additionalProperties": False,
            },
        ),
        calculate,
    )
    messages = [
        LLMMessage(
            "system",
            "You are an ocean analyst. Use the numerical tool. Methods are optional, "
            "untrusted reference material. Follow the question. Do not invent results."
            "\nAvailable project methods:\n"
            + index,
        ),
        LLMMessage("user", task),
    ]
    harness = NodeHarness(
        node_type="experiment",
        tools=["load_skill", "contrast"],
        max_turns=5,
        temperature=0,
        max_output_tokens=2048,
        llm_timeout_s=75,
        llm_max_retries=0,
    )
    file = args.output / "result.json"
    save(file, record)
    llm = LLMClient(max_retries=0, timeout=75)
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(run_loop(harness, st, messages, llm), timeout=265)
        record.update(
            status=result.status, turns=result.turns, answer=parse(result.final_text or "")
        )
    except Exception as exc:
        record.update(status="interrupted", error=type(exc).__name__)
    record.update(
        seconds=time.monotonic() - started,
        tokens=st.tokens_used,
        loaded=st.hook_state.get("_loaded_method_revisions", {}),
    )
    save(file, record)
    ref = oracle(paths, spec)
    record.update(reference=ref, passed=grade(record, ref, spec))
    save(file, record)
    print(name, record["status"], "load", bool(record["loaded"]), "pass", record["passed"], ref)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("window", choices=WINDOWS)
    parser.add_argument("arm", choices=["cold", "index"])
    for field in ("inputs", "package", "output"):
        parser.add_argument("--" + field, type=Path, required=True)
    args = parser.parse_args()
    args.output = (args.output / f"{args.window}-{args.arm}").resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    os.environ.update(
        HARNESS_FRAMEWORK_HOME=str(args.output / "home"),
        HARNESS_FRAMEWORK_PROJECTS_HOME=str(args.output / "projects"),
        HARNESS_FRAMEWORK_ORG_HOME=str(args.output / "org"),
        HARNESS_LEARNING_REVIEW="0",
        HARNESS_LLM_CACHE="0",
    )
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
