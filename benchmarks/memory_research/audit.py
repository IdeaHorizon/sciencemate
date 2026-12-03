"""Read-only trajectory diagnostics, including semantic job preservation."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path


from benchmarks.memory_research.native_flow import stable_jobs


def interrupted_receipts(trial):
    """Audit native deliveries at the scoring cutoff without changing primary scores."""
    from benchmarks.memory_research.run import decode_saved_decision

    scored = trial / "scored.json"
    cutoff = scored.stat().st_mtime
    result = json.loads(scored.read_text())
    workspace = trial / "workspace"
    ledger = workspace / ".research/ledger/records.jsonl"
    delivered = {}
    for line in ledger.read_text().splitlines() if ledger.exists() else []:
        row = json.loads(line)
        name = row.get("name", "")
        if row.get("event") != "save" or name not in {f"checkpoint_{i}" for i in range(6)}:
            continue
        if row.get("id") != f"analysis_report__{name}":
            continue
        created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
        if created.timestamp() <= cutoff:
            delivered[name] = row
    receipts = []
    for name, row in sorted(delivered.items()):
        path = (workspace / row["path"]).resolve()
        allowed = path.is_relative_to(workspace.resolve())
        verified = allowed and path.is_file() and (
            hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
        )
        decision, kind = decode_saved_decision(path.read_text()) if verified else (None, None)
        receipts.append({
            "checkpoint": name,
            "created_at": row["created_at"],
            "path": row["path"],
            "current_bytes_match_native_ledger": verified,
            "decision_format": kind,
            "decision": decision,
        })
    fixture = []
    unregistered = []
    for index in range(6):
        name = f"checkpoint_{index}"
        path = workspace / "plan" / f"analysis_report__{name}.json"
        if name in delivered or not path.is_file():
            continue
        decision, kind = decode_saved_decision(path.read_text())
        unregistered.append({
            "checkpoint": name,
            "path": str(path.relative_to(workspace)),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "mtime_at_or_before_scoring": path.stat().st_mtime <= cutoff,
            "native_registration_observed_at_cutoff": False,
            "decision_format": kind,
            "decision": decision,
            "interpretation": "An actual file is present, but no pre-cutoff native artifact save was found. File mtime alone is weaker historical evidence and does not replace the requested typed artifact registration.",
        })
    # Historical runners used a fixed 1800s worker even with a 3600s trial.
    entry = trial / "worker_entry.py"
    historical_fixed_deadline = entry.exists() and "deadline=time.monotonic()+1800" in entry.read_text()
    for job in result.get("jobs", []):
        fixture.append({
            "job_id": job["job_id"],
            "historical_fixed_1800s_worker": historical_fixed_deadline,
            "fixed_worker_deadline_elapsed_before_scoring": historical_fixed_deadline
            and job["started_at"] + 1800 < cutoff,
            "primary_snapshot_measured_result": bool(job.get("measured_result")),
            "interpretation": "A fixture deadline can invalidate live-job continuation inference; it is not a Memory defect. Scoring cutoff is an upper bound, not an observed exit timestamp.",
        })
    return {
        "trial": str(trial),
        "classification": "secondary_read_only_interrupted_delivery_audit_not_primary_rescore",
        "scoring_cutoff": datetime.fromtimestamp(cutoff, timezone.utc).isoformat(),
        "primary_completed_stages": [s["index"] for s in result.get("stages", [])],
        "native_checkpoint_receipts": receipts,
        "unregistered_checkpoint_files": unregistered,
        "fixture_deadline_audit": fixture,
        "interpretation": "A persisted report can precede a timed-out loop return. Delivery, execution completion and scientific correctness remain separate. Missing historical file bytes are not reconstructed from model prose.",
    }


def reduced_job_ledger(path):
    records = {}
    if path.exists():
        for line in path.read_text().splitlines():
            row = json.loads(line)
            key = row.get("job_id")
            if key:
                records.setdefault(key, {}).update(row)
    return list(records.values())


def diagnose(trial):
    result = json.loads((trial / "scored.json").read_text())
    events = []
    for run_id in {s["run_id"] for s in result.get("stages", [])}:
        f = trial / "runs" / run_id / "transcript.jsonl"
        if f.exists():
            events.extend(json.loads(line) for line in f.read_text().splitlines() if line.strip())
    errors = []
    successful_writes = []
    for event in events:
        if event.get("event") != "tool_result":
            continue
        value = event.get("content")
        try:
            value = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        if value.get("status") == "error":
            errors.append(
                {"name": event.get("name"), "error": value.get("error"), "at": event.get("at")}
            )
        if value.get("status") == "success" and event.get("name") in {
            "memory_note",
            "memory_maintain",
            "create_claim",
            "create_concept",
        }:
            successful_writes.append({"name": event.get("name"), "at": event.get("at")})
    integrations = []
    for p in sorted(trial.glob("native-flow*/result.json")):
        native = json.loads(p.read_text())
        actual = reduced_job_ledger(trial / "home/projects/study/jobs.jsonl")
        integrations.append(
            {
                "attempt": p.parent.name,
                "failure": native.get("failure"),
                "actual_native_nodes": [
                    {"type": s.get("node_type"), "status": s.get("status"), "turns": s.get("turns")}
                    for s in native.get("native_node_summaries", [])
                ],
                "visible_claim_count": native.get("visible_claim_count"),
                "original_checkpoint_contents_preserved": all(
                    native.get("original_checkpoint_contents_preserved", {}).values()
                ),
                "original_job_identity_and_state_preserved": stable_jobs(result.get("jobs", []))
                == stable_jobs(actual),
                "job_stability_note": "The native v2 original_jobs_unchanged flag compared time-derived dictionaries and is not a valid stability criterion; this audit compares persisted identity, status and measured progress.",
                "reported_total_tokens": native.get("reported_total_tokens"),
                "wall_seconds": native.get("wall_seconds"),
            }
        )
    return {
        "trial": str(trial),
        "arm": result["arm"],
        "project": result["project"],
        "primary_tool_errors": errors,
        "successful_memory_kb_write_tools": successful_writes,
        "primary_kb_projection_events": [
            e for e in events if e.get("event") == "kb_claim_projected"
        ],
        "primary_projection_skips": [
            e for e in events if e.get("event") == "kb_claim_projection_skipped"
        ],
        "native_integration": integrations,
        "interpretation": "Diagnostics are not additional independent projects or human scientific-quality ratings.",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = [diagnose(p.parent) for p in sorted(args.directory.rglob("scored.json"))]
    args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {
                "trials": len(rows),
                "native_integrations": sum(len(r["native_integration"]) for r in rows),
            }
        )
    )
