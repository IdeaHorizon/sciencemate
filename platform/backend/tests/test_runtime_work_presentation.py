"""Runtime work is visible as factual steps, never fake model/tool/approval speech."""
import json

import pytest

from app.services.execution_ingest import TranscriptAdapter
from .test_execution_foundation import AT, _context


def adapt(event, *, phase="final_work", dispatch="actual-owner", **values):
    return TranscriptAdapter().adapt({"event": event, "at": AT, "origin": "runtime_phase",
        "phase_key": phase, "node_inputs": {"private_task": "DO_NOT_PUBLISH"}, **values},
        context=_context(), adapter_state={"dispatchKey": dispatch}, event_id="event-actual")


@pytest.mark.parametrize("family", ["runtime_phase", "runtime_visual_phase"])
def test_actual_start_and_result_share_one_step_without_borrowing_the_author_activity(family):
    started = adapt(family + "_prepared")
    done = adapt(family + "_finished", status="success", pages_observed=[1, 2], pages_unobserved=[])
    assert started.kind == "step.started" and done.kind == "step.completed"
    assert started.payload["stepId"] == done.payload["stepId"]
    assert done.payload["status"] == "completed"
    assert "DO_NOT_PUBLISH" not in json.dumps([started.payload, done.payload])
    assert started.payload["stepId"] != adapt(family + "_prepared", dispatch="another-actual-owner").payload["stepId"]


def test_scientific_work_and_pixels_have_distinct_factual_steps():
    assert adapt("runtime_phase_prepared").payload["stepId"] != adapt("runtime_visual_phase_prepared").payload["stepId"]


def test_unknown_visual_result_discloses_unobserved_pages_without_a_new_permission_request():
    done = adapt("runtime_visual_phase_finished", status="unknown", pages_observed=[1],
                 pages_unobserved=[2, 3], subject_unchanged=True)
    assert done.kind == "step.completed"
    assert done.payload["status"] == "completed_with_warning"
    assert done.payload["observationStatus"] == "unknown"
    assert done.payload["pagesUnobserved"] == [2, 3]
    assert "decision" not in done.kind and "tool" not in done.kind


def test_invalid_runtime_origin_does_not_manufacture_a_phase():
    assert adapt("runtime_visual_phase_prepared", origin="document-content") is None
