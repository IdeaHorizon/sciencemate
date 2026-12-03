"""Freeze a provider recovery suite without relabelling exposed tasks as holdout."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess

from benchmarks.memory_research.prepare import digest, dump
from benchmarks.memory_research.provider import provider_config
from benchmarks.memory_research.run import verify_suite


def freeze_recovery(
    origin,
    output,
    provider,
    model,
    repo,
    request_timeout=600,
    stream=True,
    recovery_version="zju-exposed-recovery-v5-delivery",
):
    original_lock = verify_suite(origin)
    if output.exists():
        raise ValueError("Recovery suite must have a fresh destination")
    provider_config({"provider": provider})
    output.mkdir(parents=True)
    for name in original_lock["members"]:
        destination = output / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin / name, destination)
    protocol = json.loads((output / "protocol.json").read_text())
    protocol.update(
        version=protocol["version"] + "-" + recovery_version,
        provider=provider,
        model=model,
        current_ref=subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo, text=True
        ).strip(),
        classification="exposed_provider_recovery_regression_not_fresh_holdout",
        transport={"stream": stream},
        resource_policy={"require_complete_paired_pilot": True},
    )
    protocol["framework_ref"] = protocol["current_ref"]
    protocol["scoring"]["require_named_checkpoint_deliveries"] = True
    protocol["limits"]["request_timeout_seconds"] = request_timeout
    protocol["limits"]["trial_timeout_seconds"] = 3600
    protocol["dataset_policy"]["sealed_test_project"] = None
    protocol["dataset_policy"]["recovery_projects"] = ["ka_lj", "aao"]
    dump(output / "protocol.json", protocol)
    for path in (output / "projects").glob("*.json"):
        project = json.loads(path.read_text())
        project["original_split"] = project["split"]
        project["split"] = "exposed_regression"
        dump(path, project)
    exposures = origin / "test-exposures.jsonl"
    dump(
        output / "recovery-origin.json",
        {
            "origin": str(origin),
            "origin_lock_sha256": digest(origin / "lock.json"),
            "origin_exposures_sha256": digest(exposures) if exposures.exists() else None,
            "origin_exposure_count": len(exposures.read_text().splitlines())
            if exposures.exists()
            else 0,
            "classification": protocol["classification"],
            "unchanged_inputs": {
                name: value
                for name, value in original_lock["members"].items()
                if name.startswith(("public/", "private/"))
            },
            "comparison_scope": "Compare arms only within this frozen provider/model cohort; do not pool treatment effects across provider changes.",
        },
    )
    dump(
        output / "lock.json",
        {
            "protocol_version": protocol["version"],
            "members": {
                str(p.relative_to(output)): digest(p) for p in output.rglob("*") if p.is_file()
            },
            "independence": "Already exposed tasks and oracles retained unchanged. Recovery regression only, not a fresh independent test.",
        },
    )
    return verify_suite(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="MEMORY_EVAL_API_KEY")
    parser.add_argument("--request-timeout", type=int, default=600)
    args = parser.parse_args()
    freeze_recovery(
        args.origin.resolve(),
        args.output.resolve(),
        {
            "name": "zju",
            "base_url": args.base_url,
            "api_key_env": args.api_key_env,
            "preflight": "tool_call",
        },
        args.model,
        Path(__file__).resolve().parents[2],
        request_timeout=args.request_timeout,
    )
    print(str(args.output))
