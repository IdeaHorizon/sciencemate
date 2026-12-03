"""Roll up every provider-recovery attempt without replacing the original report."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from benchmarks.memory_research.report import summarize, blind_review


def assemble(root):
    cohorts, integrations, diagnostics = [], [], []
    primary_tokens = preflight_tokens = integration_tokens = 0
    missing_usage_calls = 0
    diagnostic_tokens = 0
    for directory in sorted(root.glob("zju-recovery-*-v*")):
        if not directory.is_dir():
            continue
        summary = summarize(directory)
        for calls in directory.glob("*-r*/calls.jsonl"):
            for line in calls.read_text().splitlines():
                call = json.loads(line)
                if call.get("event") == "completed" and not call.get("usage"):
                    missing_usage_calls += 1
        stop = directory / "transport-calibration-stop.json"
        if stop.exists():
            summary["classification"] = "transport_calibration_not_scientific_treatment_comparison"
            summary["operator_stop"] = json.loads(stop.read_text())
        (directory / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
        )
        packages, key = blind_review(directory)
        for name, value in [("blind-review.json", packages), ("private-review-key.json", key)]:
            (directory / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        preflight = directory / "resource-preflight.json"
        probe = json.loads(preflight.read_text()) if preflight.exists() else {}
        preflight_tokens += probe.get("usage", {}).get("total_tokens", 0)
        primary_tokens += sum(g["reported_total_tokens"] for g in summary["groups"])
        cohorts.append(
            {
                "directory": str(directory),
                "summary": summary,
                "preflight": probe,
                "batch_outcome_present": (directory / "batch-outcome.json").exists(),
                "batch_outcome": json.loads((directory / "batch-outcome.json").read_text())
                if (directory / "batch-outcome.json").exists()
                else None,
                "execution_source_audit": json.loads(
                    (directory / "execution-source-audit.json").read_text()
                )
                if (directory / "execution-source-audit.json").exists()
                else None,
                "interrupted_delivery_audit": str(
                    directory / "interrupted-artifact-receipts-v2.json"
                ) if (directory / "interrupted-artifact-receipts-v2.json").exists() else None,
            }
        )
        for path in sorted(directory.glob("*-r*/*/result.json")):
            if path.parent.name.startswith(("native-flow", "curator-probe")):
                value = json.loads(path.read_text())
                tokens = value.get("reported_total_tokens", 0)
                missing_usage_calls += sum(not call.get("usage") for call in value.get("calls", []))
                integration_tokens += tokens
                integrations.append(
                    {
                        "path": str(path),
                        "classification": value.get("classification"),
                        "failure": value.get("failure"),
                        "reported_tokens": tokens,
                        "native_nodes": value.get("native_node_summaries"),
                        "consumer_decision": value.get("consumer_decision"),
                        "consumer_status": (value.get("consumer_summary") or {}).get("status"),
                        "requested_artifact_delivered": value.get(
                            "requested_artifact_delivered",
                            value.get("consumer_decision") is not None,
                        )
                        if path.parent.name.startswith("curator-probe")
                        else None,
                        "resume_consumer_run": value.get("resume_consumer_run"),
                        "added_claim_count": len(value.get("added_claim_records", [])),
                        "scientific_acceptance": "not_inferred_from_execution_completion",
                    }
                )
        for path in sorted(directory.glob("*-r*/sse-boundary*/result.json")):
            value = json.loads(path.read_text())
            diagnostic_tokens += value.get("usage", {}).get("total_tokens", 0)
            diagnostics.append({"path": str(path), **value})
        native = directory / "result.json"
        if native.exists():
            value = json.loads(native.read_text())
            if (
                value.get("classification")
                == "known_failure_native_curator_repair_not_fresh_holdout"
            ):
                integration_tokens += value.get("reported_total_tokens", 0)
                missing_usage_calls += sum(not call.get("usage") for call in value.get("calls", []))
                returned = value.get("returned") or {}
                child = directory / "runs" / str(returned.get("child_run_id", "missing"))
                events = child / "transcript.jsonl"
                receipts = (
                    [
                        json.loads(line)
                        for line in events.read_text().splitlines()
                        if json.loads(line).get("event") == "curator_integration_receipt"
                    ]
                    if events.exists()
                    else []
                )
                integrations.append(
                    {
                        "path": str(native),
                        "classification": value["classification"],
                        "mode": value.get("mode", "integration"),
                        "failure": value.get("failure")
                        or (
                            {
                                "layer": returned.get("failure_category", "native_child"),
                                "error_type": returned.get("failure_subcategory")
                                or returned.get("error_code")
                                or "NativeChildError",
                            }
                            if returned.get("status") == "error"
                            else None
                        ),
                        "child_status": returned.get("child_status"),
                        "same_run_resumed": value.get("same_run_resumed"),
                        "reported_tokens": value.get("reported_total_tokens", 0),
                        "native_review_tool_used": value.get("native_review_tool_used"),
                        "target_marked_needs_review": value.get("target_marked_needs_review"),
                        "original_revision_retained": value.get("original_revision_retained"),
                        "scientific_research_state_unchanged": value.get(
                            "scientific_research_state_unchanged"
                        ),
                        "job_ledger_unchanged": value.get("job_ledger_unchanged"),
                        "claim_statuses_unchanged": value.get("claim_statuses_unchanged"),
                        "memory_document_unchanged": value.get("memory_document_unchanged"),
                        "integration_receipts": [
                            {
                                k: e.get(k)
                                for k in [
                                    "applicable",
                                    "verdict",
                                    "n_targets",
                                    "n_unintegrated",
                                    "n_kb_writes",
                                ]
                            }
                            for e in receipts
                        ],
                        "scientific_acceptance": "Action success is distinct from integration receipt completion and scientific correctness of every stated reason.",
                    }
                )
    connectivity = root / "zju-connectivity-v2.json"
    connectivity_tokens = (
        json.loads(connectivity.read_text()).get("usage", {}).get("total_tokens", 0)
        if connectivity.exists()
        else 0
    )
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "classification": "exposed_provider_recovery_regression_not_fresh_holdout",
        "original_report_preserved": str(root / "report.json"),
        "observed_failure_registry": str(root / "zju-failure-registry.json"),
        "cohorts": cohorts,
        "integrations": integrations,
        "transport_diagnostics": diagnostics,
        "costs": {
            "reported_primary_tokens": primary_tokens,
            "reported_preflight_and_connectivity_tokens": preflight_tokens + connectivity_tokens,
            "reported_native_integration_tokens": integration_tokens,
            "reported_diagnostic_tokens": diagnostic_tokens,
            "reported_token_lower_bound": primary_tokens
            + preflight_tokens
            + connectivity_tokens
            + integration_tokens
            + diagnostic_tokens,
            "completed_calls_without_usage": missing_usage_calls,
            "unknown_usage": "First connectivity probe received a tool call but its recorder failed; failed/cancelled requests and transport retries may have unreported charges.",
        },
        "interpretation": [
            "Compare arms only within a common frozen provider/model/transport cohort; preserve stopped and failed attempts.",
            "Machine constraints cover numeric facts, scope and job lifecycle. They do not certify scientific prose, source entailment or long-term research quality.",
            "Automatic native review is not independent domain-expert review.",
            "These tasks and sources are already exposed. Repeats do not add independent projects; no fresh-holdout superiority claim is supported.",
            "Historical controlled jobs expired after 1800s while ZJU trials allowed 3600s. The read-only artifact audits record this fixture confound; original scores remain unchanged. Future fixture lifetimes now exceed the trial budget, but a post-fix complete paired cohort is still required.",
        ],
        "remaining_acceptance_gates": [
            "Complete a paired six-stage cohort after the controlled-job lifetime correction, with all named outputs, actual original job results and unabridged failure/cost accounting.",
            "Validate scientific source entailment and condition preservation with independent blinded domain review; native tool success is insufficient.",
            "Freeze new unexposed projects and expert criteria before further scientific tuning. The two archived projects cannot establish general superiority or represent all scientific task classes.",
            "Validate real multi-day continuation and experimental/HPC workflows; accelerated replay does not establish them.",
            "Implement field-level provenance and discoverable dependent records before claiming automatic cross-entity correction; ordinary associations are not derivations.",
        ],
        "readiness": "not_certified",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = assemble(args.directory.resolve())
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(
        json.dumps(
            {
                "cohorts": len(result["cohorts"]),
                "integrations": len(result["integrations"]),
                "costs": result["costs"],
                "readiness": result["readiness"],
            },
            ensure_ascii=False,
        )
    )
