"""Read actual Analysis answers to this caller; never infer scientific approval."""
from core.artifact_provenance import true_producer
from pathlib import Path
import json


def _actual_child(state, run_id):
    # Completed exchanges intentionally leave the live dispatch checkpoint.
    # Consult the producer's existing Core birth fact, not model-authored metadata.
    if not isinstance(run_id, str) or Path(run_id).name != run_id or run_id in {".", ".."}:
        return False
    try:
        with (state.root.parent / run_id / "transcript.jsonl").open() as stream:
            for _ in range(128):
                line = stream.readline(65536)
                if not line:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("event") == "run_start":
                    return (event.get("node_type") == "analysis"
                        and event.get("parent_run_id") == state.run_id
                        and event.get("session_id") == state.session_id)
    except OSError:
        pass
    return False


def for_caller(state):
    answers = []
    for row in state.list_artifacts("analysis_report"):
        record = state.read_artifact(row["id"]) or {}
        metadata = record.get("metadata") or {}
        producer = true_producer(record)
        if (producer[0] != "analysis" or metadata.get("record") != "scientific_assessment"
                or metadata.get("parent_run_id") != state.run_id or not _actual_child(state, producer[1])):
            continue
        answers.append({"artifact_id": row["id"], "version": record.get("version"),
            "content_hash": record.get("content_hash"), "analysis_run_id": producer[1],
            "question": metadata.get("question"), "reported_disposition": metadata.get("disposition"),
            "declared_basis": metadata.get("declared_basis"),
            "reasoning_excerpt": str(record.get("content") or "")[:6000],
            "reasoning_truncated": len(str(record.get("content") or "")) > 6000,
            "manuscript_implications": metadata.get("manuscript_implications") or [],
            "evidence_observations": metadata.get("evidence_observations") or [],
            "scientific_approval_implied": False,
            "note": "Read the actual Analysis reasoning and evidence. This answer does not certify the whole manuscript or a later source revision."})
    return answers
