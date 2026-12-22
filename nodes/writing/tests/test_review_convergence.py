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


def _approved_revision(tmp_path, monkeypatch, *, concern=None, reviewer_source=False, claim_uses_reply=False):
    from core.research_intake import record_intake
    from nodes.writing import work_owner
    from nodes.writing.tests.test_rebuttable_review import _prior

    state = _state(tmp_path)
    state.session_id = "approved-revision"
    record_intake(state.project_root, "Revise this paper", session_id=state.session_id)
    owner = work_owner.accept_owner(state, {"research_question": "Full paper",
        "writing_work": {"scope": "complete_manuscript"}})
    _rendered(state)
    prior_id, _, _ = _prior(state, scope=w_referee._manuscript_scope(state))
    reply = paper_dir(state) / "response.md"
    reply.write_text("The denominator is the enrolled population.")
    state.files_read.add(str(reply))
    borrowed = None
    if reviewer_source:
        borrowed = state.project_worktree / "sources" / "reviewer-count.csv"
        borrowed.write_text("control,30")
    if claim_uses_reply:
        from nodes.writing.tests import test_author_delivery
        fixture_actions = test_author_delivery._fixture_scoped_review_actions

        def cite_response(subject_id, subject):
            actions = fixture_actions(subject_id, subject)
            checks = next(row["claim_checks"] for row in actions if row.get("claim_checks"))
            frozen = subject["metadata"]["revision_context"]["author_response"]["snapshot_path"]
            checks[0]["references"] = [{"path": frozen, "location": "sole record of the count"}]
            return actions

        monkeypatch.setattr(test_author_delivery, "_fixture_scoped_review_actions", cite_response)
    _native_reviewer(state, monkeypatch, child_id="review_of_repair", concern=concern, borrowed=borrowed)
    args = {"scope": "focused", "focus": "Which population is the denominator?",
            "paths": ["paper/manuscript/sections/results.tex"], "previous_critique_id": prior_id,
            "response_path": "paper/response.md"}
    first = asyncio.run(w_referee._referee_review(state, **args))
    assert first["revision_review"]["assessments"][0]["disposition"] == "resolved"
    if claim_uses_reply:
        monkeypatch.setattr(test_author_delivery, "_fixture_scoped_review_actions", fixture_actions)
    reply.write_text(reply.read_text() + "\nSee the updated response.")
    return state, owner["accepted_digest"], args, first


@pytest.mark.parametrize("caller", ["runtime", "author", "author_same_question"])
def test_approved_repair_then_updated_reply_reuses_only_prior_manuscript_scope(tmp_path, monkeypatch, caller):
    import json
    from nodes.writing.tools.w_deliver import review_binding_errors
    from nodes.writing.agent_loop import _revision_opinion

    state, owner, args, first = _approved_revision(tmp_path, monkeypatch)
    calls = _native_reviewer(state, monkeypatch, child_id="extra", critique_name="extra")
    if caller == "runtime":
        result = asyncio.run(w_referee._runtime_referee_review(state, owner_digest=owner,
            phase_key="final_argument:1:verify:3"))
    else:
        kwargs = {} if caller == "author" else {**args, "response_path": "",
                                                "previous_critique_id": first["critique_artifact_id"]}
        result = asyncio.run(w_referee._referee_review(state, **kwargs))
    assert not calls and result["reused_existing_observation"]
    assert result["critique_artifact_id"] == first["critique_artifact_id"]
    assert result["final_claim_coverage"] == first["final_claim_coverage"]
    assert not result["full_scope_opinion_received"]
    change = result["response_change"]
    assert change["status"] == "unreviewed" and change["current_sha256"] != change["reviewed_sha256"]
    assert _revision_opinion(result)["response_change"] == change
    assert json.loads(w_referee._compact_referee_result(json.dumps(result)))["response_change"] == change
    # Delivery still authenticates the original report against all its original inputs.
    render = json.loads((paper_dir(state) / "render_report.json").read_text())
    assert asyncio.run(review_binding_errors(state, first, render))
    assert json.loads((paper_dir(state) / "referee_report.json").read_text())["round"] == first["round"]


@pytest.mark.parametrize("change", ["response_requested", "new_question", "new_evidence",
                                    "fresh", "unresolved_concern", "full", "wrong_prior",
                                    "calculation_input", "forged_version", "reviewer_evidence", "reply_is_evidence"])
def test_repair_reuse_does_not_hide_new_or_unresolved_science(tmp_path, monkeypatch, change):
    state, owner, args, first = _approved_revision(tmp_path, monkeypatch,
        concern="major" if change == "unresolved_concern" else None,
        reviewer_source=change == "reviewer_evidence", claim_uses_reply=change == "reply_is_evidence")
    calls = _native_reviewer(state, monkeypatch, child_id="extra", critique_name="extra")
    options = {"response_requested": {"response_path": args["response_path"]},
               "new_question": {"focus": "Does the control population exclude early dropouts?"},
               "fresh": {"fresh_review": True}, "full": {"scope": "full"},
               "wrong_prior": {"previous_critique_id": args["previous_critique_id"]}}.get(change, {})
    if change == "response_requested":
        (paper_dir(state) / "response.md").write_text("New evidence: a recount excludes five withdrawals.")
    if change == "calculation_input":
        state.hook_state["writing_calculation_paths"] = ["paper/response.md"]
    if change == "forged_version":
        from nodes.writing.tools.w_common import read_json, write_json
        path = paper_dir(state) / "referee_report.json"
        report = read_json(path)
        write_json(state, path, {**report, "critique_version": report["critique_version"] + 1})
    if change == "reviewer_evidence":
        (state.project_worktree / "sources" / "reviewer-count.csv").write_text("control,29")
    if change == "new_evidence":
        data = state.project_worktree / "sources" / "corrected-count.csv"
        data.write_text("control,29")
        state.files_read.add(str(data))
    result = asyncio.run(w_referee._referee_review(state, **options))
    assert not result.get("reused_existing_observation")
    if change == "wrong_prior":
        assert result["status"] == "error" and not calls
    else:
        assert len(calls) == 1 and result["status"] == "success", result


@pytest.mark.parametrize("focus", ["", "Check the population."])
def test_fresh_whole_review_reads_current_work_first_and_focused_followup_keeps_its_issue(tmp_path, monkeypatch, focus):
    author = _state(tmp_path)
    _rendered(author)
    _native_reviewer(author, monkeypatch, concern="major", claims=False, visual=False)
    earlier = asyncio.run(w_referee._referee_review(author))
    calls = _native_reviewer(author, monkeypatch, child_id="new_reviewer", critique_name="new_critique",
                             claims=False, visual=False)
    latest = asyncio.run(w_referee._referee_review(author, fresh_review=True, focus=focus))
    dispatch, = calls
    assert latest["review_request"]["kind"] == ("focused" if focus else "full")
    assert bool(dispatch["node_inputs"].get("independent_read")) == (not focus)
    expected = [latest["subject_artifact_id"]] + ([earlier["critique_artifact_id"]] if focus else [])
    assert dispatch["forward_artifact_ids"] == expected
