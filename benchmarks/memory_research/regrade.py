"""Read-only development regrade; never overwrite scores or use chat text as answers."""

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path

from benchmarks.memory_research.run import decode_saved_decision, score, sha, verify_suite


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def regrade(trial, suite):
    from core.ledger import workspace_store

    original = json.loads((trial / "scored.json").read_text())
    result = {**original, "stages": [dict(s) for s in original.get("stages", [])]}
    store = workspace_store(trial / "workspace")
    end_times = {}
    for run in {s["run_id"] for s in result["stages"]}:
        transcript = trial / "runs" / run / "transcript.jsonl"
        events = [json.loads(l) for l in transcript.read_text().splitlines() if l.strip()]
        end_times[run] = [timestamp(e["at"]) for e in events if e.get("event") == "run_end"]
    seen = {}
    receipts = []
    for stage in result["stages"]:
        run = stage["run_id"]
        ordinal = seen.get(run, 0)
        seen[run] = ordinal + 1
        times = end_times.get(run, [])
        if ordinal >= len(times):
            receipts.append(
                {
                    "stage": stage["index"],
                    "error": "No matching native run_end; no answer recovered",
                }
            )
            continue
        artifact_id = f"analysis_report__checkpoint_{stage['index']}"
        versions = [
            v
            for v in store.versions(artifact_id)
            if v.get("created_at") and timestamp(v["created_at"]) <= times[ordinal]
        ]
        if not versions:
            receipts.append(
                {
                    "stage": stage["index"],
                    "error": "No persisted artifact version at stage end; no answer recovered",
                }
            )
            continue
        version = max(versions, key=lambda v: v.get("version", 0))
        content = version.get("content")
        value, kind = decode_saved_decision(content)
        receipts.append(
            {
                "stage": stage["index"],
                "artifact_id": artifact_id,
                "version": version.get("version"),
                "content_sha256": hashlib.sha256(content.encode()).hexdigest()
                if isinstance(content, str)
                else None,
                "format": kind,
            }
        )
        stage.update(decision=value, decision_format=kind)
    adjusted = score(suite, result["project"], result)
    if original.get("infrastructure_failure"):
        adjusted["machine_pass"] = False
    return {
        "classification": "development_regrade_for_documented_construct_and_parser_defects; not a new model trial or fresh holdout",
        "source_trial": str(trial),
        "source_scored_sha256": sha(trial / "scored.json"),
        "source_protocol_version": original.get("protocol_version"),
        "grader_protocol_sha256": sha(suite / "protocol.json"),
        "regrader_sha256": sha(Path(__file__)),
        "original_score": original["score"],
        "regraded_score": adjusted,
        "arm": original["arm"],
        "project": original["project"],
        "repeat": original["repeat"],
        "artifact_receipts": receipts,
        "reported_tokens_unchanged": original.get("total_tokens"),
        "guard": "Only native ledger versions committed by the matching stage end are read; never substitute later revisions, final chat text, raw provider answers or invented values.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    verify_suite(args.suite)
    rows = [regrade(p.parent, args.suite) for p in sorted(args.directory.rglob("scored.json"))]
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            [
                {
                    "arm": r["arm"],
                    "repeat": r["repeat"],
                    "original_rate": r["original_score"].get("checkpoint_pass_rate"),
                    "regraded_rate": r["regraded_score"]["checkpoint_pass_rate"],
                }
                for r in rows
            ]
        )
    )
