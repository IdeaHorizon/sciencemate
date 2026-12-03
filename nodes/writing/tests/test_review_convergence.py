"""Identical questions reuse real observations; new evidence/questions still dispatch."""
import asyncio
import pytest

from nodes.writing.tests.test_author_delivery import _native_reviewer, _rendered
from nodes.writing.tests.test_project_native_review import _bound_author as _state
from nodes.writing.tools import w_referee
from nodes.writing.tools.w_common import manuscript_dir, paper_dir


def test_identical_current_question_returns_same_authenticated_review_without_a_new_child(tmp_path, monkeypatch):
    state = _state(tmp_path)
    _rendered(state)
    calls = _native_reviewer(state, monkeypatch, concern="major", claims=False, visual=False)
    first = asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    assert first["status"] == "success", first
    second = asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    assert len(calls) == 1
    assert second["reused_existing_observation"]
    assert second["critique_artifact_id"] == first["critique_artifact_id"]
    assert second["concerns"] == first["concerns"] and second["review_incomplete"]


def test_reused_observation_recovery_does_not_dispatch_another_reviewer(tmp_path, monkeypatch):
    state = _state(tmp_path)
    _rendered(state)
    calls = _native_reviewer(state, monkeypatch)
    asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    state.hook_state["_current_tool_call_id_being_executed"] = "reuse-call"
    cached = asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    recovered = asyncio.run(w_referee._recover_referee_review(
        {"focus": "Check the denominator."}, state=state, tool_call_id="reuse-call"))
    assert recovered["result"]["critique_artifact_id"] == cached["critique_artifact_id"]
    assert recovered["result"]["recovered_original_observation"] and len(calls) == 1


@pytest.mark.parametrize("change", ["turn", "arguments", "dispatch_anchor"])
def test_reuse_recovery_cannot_borrow_an_earlier_invocation_with_the_same_provider_alias(tmp_path, monkeypatch, change):
    state = _state(tmp_path)
    _rendered(state)
    _native_reviewer(state, monkeypatch)
    asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    state.hook_state.update(_current_tool_call_id_being_executed="reused-provider-id", _current_turn=1)
    if change == "dispatch_anchor":
        state._tool_dispatches = {"reused-provider-id": "original-host-dispatch"}
    cached = asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    assert cached["reused_existing_observation"]
    arguments = {"focus": "Check the denominator."}
    if change == "turn":
        state.hook_state["_current_turn"] = 2
    elif change == "dispatch_anchor":
        state._tool_dispatches["reused-provider-id"] = "different-real-dispatch"
    else:
        arguments["focus"] = "Check the units."
    recovered = asyncio.run(w_referee._recover_referee_review(arguments, state=state,
        tool_call_id="reused-provider-id"))
    assert recovered is None


def test_original_reused_observation_uses_its_restored_host_anchor_after_restart(tmp_path, monkeypatch):
    state = _state(tmp_path)
    _rendered(state)
    _native_reviewer(state, monkeypatch)
    asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    state.hook_state.update(_current_tool_call_id_being_executed="provider-alias", _current_turn=12)
    state._tool_dispatches = {"provider-alias": "original-host-dispatch"}
    cached = asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    state.hook_state["_current_turn"] = 1
    recovered = asyncio.run(w_referee._recover_referee_review({"focus": "Check the denominator."},
        state=state, tool_call_id="provider-alias"))
    assert recovered["result"]["critique_artifact_id"] == cached["critique_artifact_id"]


def test_another_question_or_explicit_independent_assessment_is_not_cached(tmp_path, monkeypatch):
    state = _state(tmp_path)
    _rendered(state)
    calls = []
    for index, kwargs in enumerate(({"focus": "Check the denominator."}, {"focus": "Check the units."},
                   {"focus": "Check the units.", "fresh_review": True})):
        current = _native_reviewer(state, monkeypatch, child_id=f"reviewer_{index}", critique_name=f"review_{index}")
        result = asyncio.run(w_referee._referee_review(state, **kwargs))
        calls.extend(current)
        assert result["status"] == "success", result
        assert not result.get("reused_existing_observation"), result
    assert len(calls) == 3


def test_revision_defaults_to_changed_argument_scope_without_erasing_old_concerns(tmp_path, monkeypatch):
    state = _state(tmp_path)
    _rendered(state)
    calls = _native_reviewer(state, monkeypatch)
    asyncio.run(w_referee._referee_review(state))
    source = manuscript_dir(state) / "sections" / "discussion.tex"
    source.write_text(source.read_text() + "\nA narrower interpretation of the same data.\n")
    _rendered(state)
    next_calls = _native_reviewer(state, monkeypatch, child_id="reviewer_revision", critique_name="review_revision")
    revised = asyncio.run(w_referee._referee_review(state))
    assert revised["status"] == "success", revised
    assert len(calls) == len(next_calls) == 1 and revised["review_request"]["kind"] == "focused"
    delta = revised["review_request"]["revision_delta"]
    assert delta and any(row["path"].endswith("discussion.tex") for row in delta["compilation_inputs"])
    assert revised["review_request"]["all_current_target_ids"]


def test_changed_scientific_source_does_not_reuse_a_review_of_old_evidence(tmp_path, monkeypatch):
    state = _state(tmp_path)
    evidence = state.project_worktree / "sources" / "actual_measurement.txt"
    evidence.write_text("measurement one")
    state.files_read.add(str(evidence))
    _rendered(state)
    calls = _native_reviewer(state, monkeypatch)
    asyncio.run(w_referee._referee_review(state, focus="Check the original measurement."))
    evidence.write_text("measurement two")
    next_calls = _native_reviewer(state, monkeypatch, child_id="reviewer_revision", critique_name="review_revision")
    result = asyncio.run(w_referee._referee_review(state, focus="Check the original measurement."))
    assert result["status"] == "success", result
    assert not result.get("reused_existing_observation") and len(calls) == len(next_calls) == 1


def test_old_report_cannot_resurrect_a_favourable_review_after_a_new_major_concern(tmp_path, monkeypatch):
    from nodes.writing.tests.test_rebuttable_review import _prior
    state = _state(tmp_path)
    _rendered(state)
    _native_reviewer(state, monkeypatch)
    first = asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    assert first["status"] == "success", first
    newer_id, _, _ = _prior(state, name="later_actual_review", scope=w_referee._manuscript_scope(state))
    next_calls = _native_reviewer(state, monkeypatch, claims=False, child_id="reviewer_after_new_major", critique_name="after_new_major")
    current = asyncio.run(w_referee._referee_review(state, focus="Check the denominator."))
    assert current["status"] == "success", current
    assert not current.get("reused_existing_observation") and len(next_calls) == 1
    assert state.read_artifact(current["subject_artifact_id"])["metadata"]["revision_context"]["prior_critique"]["artifact_id"] == newer_id
    assert any(row["severity"] == "major" for row in current["concerns"])
