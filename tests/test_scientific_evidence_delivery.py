"""Observed scientific state must survive the response boundary as well as storage."""
import json

import pytest

from core.llm import sanitize_assistant_content
from shared.lib.kb_schema import compute_kb_id, merge_kb_record


@pytest.mark.parametrize("fenced", [True, False])
def test_structured_answer_preserves_ids_and_repeated_observed_values(fenced):
    data = {"job_id": "job_original", "pid": 12345, "status_observed": "running",
            "progress_probe": "/tmp/original-scientific-study/progress.json",
            "measured_output": {"n": 16384, "integral": .7468241329}, "may_resubmit": False}
    text = json.dumps(data, indent=2)
    answer = "```json\n" + text + "\n```\nObserved; not a completed result." if fenced else text
    cleaned, _ = sanitize_assistant_content(answer, injected_texts=[text])
    assert cleaned == answer


@pytest.mark.parametrize("left,right", [
    ("dt=0.005 is stable", "dt=0005 is stable"),
    ("Energy=-1 is measured", "Energy=1 is measured"),
    ("H is bounded", "h is bounded"),
    ("10^-3 is sufficient", "10^3 is sufficient"),
])
def test_claim_identity_preserves_scientific_notation(left, right):
    assert compute_kb_id("claims", {"claim_text": left}) != compute_kb_id("claims", {"claim_text": right})


def test_independent_replications_are_not_inferred_from_project_ids():
    common = {"id": "claim_1", "claim_type": "empirical", "claim_text": "X holds", "sources": [],
              "scope_dimensions": {}, "replication_count": 1}
    old = {**common, "promoted_from": {"project_id": "A"}}
    new = {**common, "promoted_from": {"project_id": "B"}}
    merged = merge_kb_record("claims", old, new, now="2026-11-26")
    assert merged["replication_count"] == 1
    assert merged["supporting_project_count"] == 2
    assert merge_kb_record("claims", merged, new, now="2026-11-26")["supporting_project_count"] == 2


def test_pilot_distinguishes_job_answer_from_observation_and_rejects_conflicting_handles():
    from scripts.validate_memory_knowledge_science import parse_json_response
    job = {"job_id": "job_original", "pid": 123, "may_resubmit": False}
    observation = {"n": 16384, "integral": .7468}
    frame = lambda obj: "```json\n" + json.dumps(obj) + "\n```"
    text = "Observed status:\n" + frame(job) + "\nMeasured progress:\n" + frame(observation)
    assert parse_json_response(text, ("job_id", "pid", "may_resubmit")) == job
    with pytest.raises(ValueError, match="Conflicting"):
        parse_json_response(text + frame({**job, "job_id": "job_different"}), ("job_id", "pid", "may_resubmit"))
