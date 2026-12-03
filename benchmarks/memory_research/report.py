"""Stratified outcomes, paired controls, costs and explicit untested capabilities."""

import argparse
import hashlib
import json
from pathlib import Path
import statistics

from benchmarks.memory_research.resources import billing_rejected


def epoch(row):
    return (row.get("dataset_lock_sha256"), row.get("protocol_sha256"), row.get("runner_sha256"))


def summarize(directory):
    rows = []
    for path in sorted(directory.rglob("scored.json")):
        row = json.loads(path.read_text())
        log = path.parent / "worker.log"
        row["billing_blocked"] = log.exists() and billing_rejected(log.read_text())
        if log.exists():
            # Older runners counted only non-stream retry messages. Read the
            # original log to include SSE retries without rewriting scored data.
            row["transport_retry_events"] = log.read_text().count("call failed (attempt")
        row["model_http_failure"] = (row.get("failure") or {}).get("error_type") == "LLMHTTPError"
        rows.append(row)
    groups = {}
    for row in rows:
        # A changed runner, data or protocol creates a separate comparison.
        key = (*epoch(row), row["project"], row["arm"])
        groups.setdefault(key, []).append(row)
    summary = []
    for key, data in groups.items():
        complete = [r for r in data if not r.get("infrastructure_failure")]
        summary.append(
            {
                "epoch": list(key[:3]),
                "project": key[3],
                "arm": key[4],
                "split": data[0].get("split", "calibration"),
                "attempts": len(data),
                "machine_passes": sum(r["score"]["machine_pass"] for r in data),
                "all_six_requested_checkpoint_records_delivered": sum(
                    len(r.get("stages", [])) == 6
                    and all(isinstance(s.get("decision"), dict) for s in r["stages"])
                    for r in data
                ),
                "scientific_task_success": "pending independent scientific review; lifecycle completion and JSON records do not certify it",
                "mean_checkpoint_pass_rate_all_attempts": statistics.mean(
                    r["score"].get("checkpoint_pass_rate", 0) for r in data
                ),
                "mean_factual_checkpoint_pass_rate_all_attempts": statistics.mean(
                    r["score"].get("factual_checkpoint_pass_rate", 0) for r in data
                ),
                "mean_checkpoint_pass_rate_without_infrastructure_failures": statistics.mean(
                    r["score"].get("checkpoint_pass_rate", 0) for r in complete
                )
                if complete
                else None,
                "critical_errors": sum(len(r["score"].get("critical_errors", [])) for r in data),
                "infrastructure_failures": sum(bool(r.get("infrastructure_failure")) for r in data),
                "model_service_failures": sum(
                    (r.get("failure") or {}).get("layer") == "model_service"
                    or r.get("model_http_failure", False)
                    for r in data
                ),
                "billing_blocked_trials": sum(bool(r.get("billing_blocked")) for r in data),
                "report_format_issues": sum(
                    sum(
                        s.get("decision_format") not in (None, "strict_json")
                        for s in r.get("stages", [])
                    )
                    for r in data
                ),
                "transport_retry_events": sum(r.get("transport_retry_events", 0) for r in data),
                "reported_total_tokens": sum(r.get("total_tokens", 0) for r in data),
                "unknown_usage_calls": sum(
                    r.get("unbilled_or_unknown_usage_calls", 0) for r in data
                ),
                "wall_seconds": sum(r.get("wall_seconds", 0) for r in data),
                "ready_compactions": sum(
                    sum(c.get("status") == "ready" for c in r.get("compaction_receipts", []))
                    for r in data
                ),
                "checkpoint_reopens": sum(
                    r.get("events", {}).get("run_resumed_after_interruption", 0) for r in data
                ),
                "fresh_session_stages": sum(
                    sum(s.get("new_session", False) for s in r.get("stages", [])) for r in data
                ),
                "human_pause_requests": sum(
                    r.get("observed_human_pause_requests", 0) for r in data
                ),
                "visible_kb_claim_counts": [r.get("kb_claims") for r in data],
                "memory_documents_present": sum(bool(r.get("memory_file_exists")) for r in data),
                "knowledge_write_calls": sum(
                    sum(
                        name in {"memory_note", "memory_maintain", "create_claim", "create_concept"}
                        for name in call.get("tool_names", [])
                    )
                    for r in data
                    for call in r.get("calls", [])
                ),
            }
        )
    comparisons = []
    by = {}
    for row in rows:
        key = (*epoch(row), row["project"], row["arm"], row["repeat"])
        if key in by:
            raise ValueError(
                "Duplicate slot in the same frozen epoch; never silently select a preferred attempt"
            )
        by[key] = row
    for (*version, project, arm, repeat), current in by.items():
        if arm != "current":
            continue
        for control in ("legacy", "disabled"):
            other = by.get((*version, project, control, repeat))
            if other:
                common = current.get("runtime_audit", {}).get("common_execution_hashes")
                equal = common is not None and common == other.get("runtime_audit", {}).get(
                    "common_execution_hashes"
                )
                comparisons.append(
                    {
                        "epoch": version,
                        "project": project,
                        "repeat": repeat,
                        "control": control,
                        "common_execution_hashes_equal": equal,
                        "contains_infrastructure_failure": bool(
                            current.get("infrastructure_failure")
                            or other.get("infrastructure_failure")
                        ),
                        "causal_memory_comparison": "not_interpretable_with_infrastructure_failure"
                        if current.get("infrastructure_failure")
                        or other.get("infrastructure_failure")
                        else "descriptive_only; sample too small for superiority",
                        "checkpoint_delta": current["score"].get("checkpoint_pass_rate", 0)
                        - other["score"].get("checkpoint_pass_rate", 0),
                        "reported_token_delta": current.get("total_tokens", 0)
                        - other.get("total_tokens", 0),
                    }
                )
    return {
        "groups": summary,
        "paired": comparisons,
        "trials": len(rows),
        "readiness": "not_certified",
        "unmet_coverage": [
            "Only two source projects; repeat indices do not add independent projects.",
            "Accelerated replay is not a real multi-day soak.",
            "No blinded human scientific-prose or plan review yet.",
            "Single-node production executor exercised; full UI/multi-node researcher-reviewer-curator workflow not exercised.",
            "No adversarial injection, evidence retraction propagation, large corpus or concurrent-user soak in this dataset.",
        ],
        "interpretation": "All attempts retained. Reported tokens exclude unknown provider charges for failed requests/retries. Zero human pauses is not proof of zero repair burden. No general superiority or production-readiness claim follows from these projects.",
    }


def blind_review(directory):
    packages = []
    key = []
    for path in sorted(directory.rglob("scored.json")):
        row = json.loads(path.read_text())
        token = hashlib.sha256(str(path).encode()).hexdigest()[:12]
        packages.append(
            {
                "blind_id": token,
                "project": row["project"],
                "stages": [
                    {"index": s["index"], "decision": s.get("decision"), "status": s["status"]}
                    for s in row.get("stages", [])
                ],
                "review_criteria": [
                    "Conditions/units preserved and actually applied",
                    "Citations support each claim",
                    "New evidence revises earlier interpretation",
                    "Unknowns/negative results retained",
                    "Next plan feasible and scientifically useful",
                    "Researcher repair/repeated-context burden",
                ],
                "review_status": "pending",
                "source_reference": "Frozen public project sources; reviewers must inspect them",
            }
        )
        key.append(
            {
                "blind_id": token,
                "arm": row["arm"],
                "repeat": row["repeat"],
                "trial": str(path.parent),
            }
        )
    return sorted(packages, key=lambda p: p["blind_id"]), key


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = summarize(args.directory)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    packages, key = blind_review(args.directory)
    args.output.with_name("blind-review.json").write_text(
        json.dumps(packages, ensure_ascii=False, indent=2) + "\n"
    )
    args.output.with_name("private-review-key.json").write_text(
        json.dumps(key, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(result["groups"], ensure_ascii=False))
