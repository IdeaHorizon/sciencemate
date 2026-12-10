"""A scoped observation can release the waiting author, independently of a signed review."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core.bootstrap import bootstrap
from core.loader import load_harness
from core.loop_hooks import HookContext, get_loop_hook, run_on_end, run_on_turn_end
from core.review_findings import receive
from core.task_outcome import task_outcome
from core.tool_registry import execute
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject


@pytest.fixture
def study(tmp_path):
    bootstrap()
    author = _bound_author(tmp_path)
    subject = _subject(author, "shared subject")
    reviewer = _reviewer(author)
    reviewer.parent_dispatch_id = "accepted-early-review"
    paper = author.read_artifact(subject["id"])
    pin = {"artifact_id": subject["id"], "version": paper["version"], "content_hash": paper["content_hash"]}
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "review_subject": pin,
        "review_waiting_author": author.run_id, "review_waiting_dispatch_id": reviewer.parent_dispatch_id,
        "review_sequence": "before_revision", "source_node_type": "writing"}
    ctx = HookContext(load_harness("_reviewer"), reviewer, [], 4)
    return author, ctx, pin


def end_turn(ctx, tool, payload):
    hook = get_loop_hook("reviewer_critique_lands")
    ctx.tool_call_records = [{"name": tool, "result": payload}]
    return asyncio.run(run_on_turn_end([hook], ctx))


def publish(state, **kwargs):
    return asyncio.run(execute("record_manuscript_finding", state, key="numerator",
                               text="The caption counts 8 samples but the source table gives 4 paired patients.",
                               **kwargs))


def test_optional_handoff_releases_author_with_real_bound_finding(study):
    author, ctx, pin = study
    state = ctx.state
    assert not end_turn(ctx, "execute_python", {"status": "success", "returncode": 1, "stdout_tail": "failed"})
    assert not end_turn(ctx, "read_artifact", {"status": "success", "field": "metadata", "content": "Table inventory"})
    prompt = end_turn(ctx, "read_argument_context", {"status": "success",
                      "manuscript": [{"content": "The study has four paired patients."}]})
    assert "ready_for_author" in prompt[0].content
    assert not end_turn(ctx, "read_file", {"status": "success", "content": "same source"})
    note = publish(state)
    assert "review_stage_handoff" not in note
    assert not end_turn(ctx, "record_manuscript_finding", note)
    assert not state.hook_state.get("_loop_terminal")
    note = publish(state, ready_for_author=True, unchecked_scope="The survival model has not been verified.")
    assert not end_turn(ctx, "record_manuscript_finding", note)
    partial = note["review_stage_handoff"]
    assert partial["subject"] == pin and partial["author_run_id"] == author.run_id
    assert partial["unchecked_scope"] == "The survival model has not been verified."
    assert partial["finding"] == note["published_finding"] and partial["complete_review"] is False
    assert state.hook_state["_loop_terminal"]["requested_by"] == "reviewer_before_revision"
    asyncio.run(run_on_end([get_loop_hook("reviewer_critique_lands")], ctx, SimpleNamespace(status="completed")))
    assert task_outcome(state)["outcome"] == "partial" and task_outcome(state)["reported_by"] == "reviewer_before_revision"
    assert not state.list_artifacts("review_critique", own_only=True)
    assert receive(author, state.run_id, pin["artifact_id"])[0]["text"] == note["published_finding"]["text"]
    assert len([e for e in map(json.loads, state.transcript_path.read_text().splitlines())
                if e["event"] == "review_stage_handed_to_author"]) == 1


@pytest.mark.parametrize("mutation", ["different_author", "old_dispatch", "final_review", "different_version"])
def test_no_early_handoff_outside_current_owner_subject_and_dispatch(study, mutation):
    _, ctx, _ = study
    state = ctx.state
    inputs = state.hook_state["node_inputs"]
    if mutation == "different_author":
        inputs["review_waiting_author"] = "another-owner"
    elif mutation == "old_dispatch":
        state.parent_dispatch_id = "new-assignment"
    elif mutation == "final_review":
        inputs["review_sequence"] = "independent_only"
    else:
        inputs["review_subject"]["version"] += 1
    assert not end_turn(ctx, "execute_python", {"status": "success", "returncode": 0, "stdout_tail": "two estimates"})
    note = publish(state, ready_for_author=True)
    assert "review_stage_handoff" not in note
    assert not end_turn(ctx, "record_manuscript_finding", note)
    assert not state.hook_state.get("_loop_terminal") and task_outcome(state) is None


def test_signing_in_same_batch_keeps_independent_review(study):
    _, ctx, pin = study
    state = ctx.state
    note = publish(state, ready_for_author=True)
    signed = asyncio.run(execute("submit_scientific_review", state, review={"summary": "Counts disagree in this table."}))
    assert signed["status"] == "success"
    ctx.tool_call_records = [{"name": "record_manuscript_finding", "result": note},
                             {"name": "submit_scientific_review", "result": signed}]
    asyncio.run(run_on_turn_end([get_loop_hook("reviewer_critique_lands")], ctx))
    assert state.hook_state["_loop_terminal"]["requested_by"] == "reviewer_critique_lands"
    assert not state.hook_state.get("_scoped_review_returned")


def test_recover_only_the_original_dispatch_finding_and_scope(study):
    from nodes._reviewer.tools.submit_review import _recover_finding

    _, ctx, _ = study
    state = ctx.state
    call = "record-scoped-finding"
    state.hook_state["_current_tool_call_id_being_executed"] = call
    state._tool_dispatches = {call: "host-anchor"}
    state.append_transcript("run_start", parent_dispatch_id=state.parent_dispatch_id)
    args = {"key": "table denominators", "text": "Table 1 reports independent observations for paired data.",
            "ready_for_author": True, "unchecked_scope": "Figure 4 has not been verified."}
    first = asyncio.run(execute("record_manuscript_finding", state, **args))
    assert _recover_finding(args, state=state, tool_call_id=call)["result"] == first
    state.parent_dispatch_id = "different delegation of the same reviewed manuscript"
    state.hook_state["node_inputs"]["review_waiting_dispatch_id"] = state.parent_dispatch_id
    state.append_transcript("run_start", parent_dispatch_id=state.parent_dispatch_id)
    recovered = _recover_finding(args, state=state, tool_call_id=call)["result"]
    assert recovered["published_finding"] == first["published_finding"] and "review_stage_handoff" not in recovered


def test_cutoff_returns_published_observation_even_if_no_draft_or_calculation(study):
    from nodes._reviewer.hooks import _land_partial_critique

    author, ctx, pin = study
    state = ctx.state
    finding = publish(state)["published_finding"]
    state.hook_state["node_inputs"]["source_node_type"] = "_project"
    # The author has since replaced the project head. The timed review is
    # bound to the previous immutable version and may still report on it.
    original = author.read_artifact(pin["artifact_id"])
    author.save_artifact("manuscript", original["name"], "Replacement text", metadata=original.get("metadata"))
    assert receive(author, state.run_id, pin["artifact_id"]) == []
    cutoff = {"subject": pin, "draft_changed": False, "calculations": []}
    _land_partial_critique(ctx, SimpleNamespace(), deadline_work=cutoff)
    _land_partial_critique(ctx, SimpleNamespace(), deadline_work=cutoff)
    records = state.list_artifacts("review_critique", own_only=True)
    assert len(records) == 1
    record = state.read_artifact(records[0]["id"])
    payload = json.loads(record["content"])
    assert record["version"] == 1 and payload["verdict"] is None and payload["review_incomplete"]
    assert payload["review_subject"] == pin and payload["concerns"] == []
    assert payload["published_findings"] == [{**finding, "complete_review": False}]
    assert receive(author, state.run_id, pin["artifact_id"], review_subject={**pin, "content_hash": "wrong"}) == []
