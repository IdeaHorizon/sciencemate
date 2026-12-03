"""Balanced trial scheduling with billing preflight and explicit launch budget."""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

from benchmarks.memory_research.resources import (
    balance_preflight,
    billing_rejected,
    reported_tokens,
)


def receipt(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


async def batch(suite, output, project, concurrency, max_reported_tokens):
    if max_reported_tokens <= 0:
        raise ValueError("A positive explicit batch token launch budget is required")
    protocol = json.loads((suite / "protocol.json").read_text())
    output.mkdir(parents=True, exist_ok=True)
    if list(output.iterdir()):
        raise ValueError("Use a fresh batch directory; preserve previous attempts")
    receipt(
        output / "resource-plan.json",
        {
            "project": project,
            "concurrency": concurrency,
            "max_reported_tokens": max_reported_tokens,
            "resource_policy": protocol.get("resource_policy", {}),
            "batch_driver_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "budget_semantics": "Launch threshold on reported successful-call tokens; in-flight and unknown failed/retry usage are not a hard invoice cap",
        },
    )
    preflight = await balance_preflight(protocol)
    receipt(output / "resource-preflight.json", preflight)
    if not preflight["allowed"]:
        result = {
            "status": "blocked_before_model_or_test_exposure",
            "reason": preflight["reason"],
            "trial_processes_started": 0,
        }
        receipt(output / "batch-stop.json", result)
        print(json.dumps(result), flush=True)
        return result
    runner = output / "frozen-runner.py"
    runner.write_bytes(Path(__file__).with_name("run.py").read_bytes())
    (output / "frozen-batch.py").write_bytes(Path(__file__).read_bytes())
    env = {**os.environ, "HARNESS_EVALUATION_REPO": str(Path(__file__).resolve().parents[2])}
    semaphore = asyncio.Semaphore(concurrency)
    stop_reason = None
    arms = protocol["arms"]
    project_spec = json.loads((suite / "projects" / (project + ".json")).read_text())

    async def one(arm, repeat):
        nonlocal stop_reason
        async with semaphore:
            if reported_tokens(output) >= max_reported_tokens:
                stop_reason = stop_reason or "reported_token_launch_budget_reached"
            if stop_reason:
                return {
                    "arm": arm,
                    "repeat": repeat,
                    "status": "not_started",
                    "reason": stop_reason,
                }
            with (output / f"{project}-{arm}-r{repeat}.launcher.log").open("x") as log:
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(runner),
                    "trial",
                    "--suite",
                    str(suite),
                    "--output",
                    str(output),
                    "--project",
                    project,
                    "--arm",
                    arm,
                    "--repeat",
                    str(repeat),
                    stdout=log,
                    stderr=asyncio.subprocess.STDOUT,
                    env=env,
                )
                code = await process.wait()
            trial = output / f"{project}-{arm}-r{repeat}"
            worker_log = trial / "worker.log"
            if worker_log.exists() and billing_rejected(worker_log.read_text()):
                stop_reason = "provider_billing_rejection"
                receipt(
                    output / "batch-stop.json",
                    {
                        "status": "stopped_launching",
                        "reason": stop_reason,
                        "evidence": str(worker_log),
                    },
                )
            result = {
                "project": project,
                "arm": arm,
                "repeat": repeat,
                "status": "attempted",
                "launcher_returncode": code,
            }
            print(json.dumps(result), flush=True)
            return result

    slots = [
        (arm, repeat)
        for repeat in project_spec.get("replicates", protocol["replicates"])
        for arm in arms[repeat % len(arms) :] + arms[: repeat % len(arms)]
    ]
    if protocol.get("resource_policy", {}).get("require_complete_paired_pilot"):
        pilot, remaining = slots[: len(arms)], slots[len(arms) :]
        outcomes = list(await asyncio.gather(*(one(*slot) for slot in pilot)))
        if remaining and not stop_reason:
            incomplete = []
            for arm, repeat in pilot:
                scored = output / f"{project}-{arm}-r{repeat}" / "scored.json"
                row = json.loads(scored.read_text()) if scored.exists() else {}
                stages = row.get("stages", [])
                missing_deliveries = protocol.get("scoring", {}).get(
                    "require_named_checkpoint_deliveries"
                ) and any(
                    not isinstance(stage.get("decision"), dict) or not stage["decision"]
                    for stage in stages
                )
                if (
                    row.get("infrastructure_failure")
                    or len(stages) != 6
                    or missing_deliveries
                    or any(stage.get("status") != "completed" for stage in stages)
                ):
                    incomplete.append({"arm": arm, "repeat": repeat})
            if incomplete:
                stop_reason = "paired_pilot_incomplete"
                receipt(
                    output / "batch-stop.json",
                    {
                        "status": "stopped_launching",
                        "reason": stop_reason,
                        "incomplete_pilot_slots": incomplete,
                        "interpretation": "Retain every pilot outcome. Do not spend on repeat blocks before a full paired agent trajectory can finish; factual scientific errors do not trigger this execution gate.",
                    },
                )
        outcomes.extend(await asyncio.gather(*(one(*slot) for slot in remaining)))
    else:
        outcomes = await asyncio.gather(*(one(*slot) for slot in slots))
    result = {
        "status": "stopped_launching" if stop_reason else "all_slots_attempted",
        "reason": stop_reason,
        "slots": outcomes,
        "reported_tokens": reported_tokens(output),
        "max_reported_tokens": max_reported_tokens,
        "budget_semantics": "Stops NEW slots once reported successful-call tokens reach the threshold; in-flight trials may finish. This is not a hard invoice cap; failed/retried request usage can be unknown.",
    }
    receipt(output / "batch-outcome.json", result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--project", choices=["ka_lj", "aao"], required=True)
    parser.add_argument("--concurrency", type=int, default=3, choices=range(1, 4))
    parser.add_argument("--max-reported-tokens", type=int, required=True)
    args = parser.parse_args()
    result = asyncio.run(
        batch(
            args.suite.resolve(),
            args.output.resolve(),
            args.project,
            args.concurrency,
            args.max_reported_tokens,
        )
    )
    raise SystemExit(0 if result["status"] == "all_slots_attempted" else 2)
