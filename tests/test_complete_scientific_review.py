"""One native scientific opinion, real identity/reference binding, no model-quality claim."""
import asyncio
import copy
import hashlib
import json
from pathlib import Path

import pytest

from core.loader import load_harness
from core.review_revision import validate_review_references
from core.tool_registry import list_tools_for_node, execute
from nodes._reviewer.tools.critique_builder import _DRAFT_KEY, _compose_review_critique
from nodes._reviewer.tools.submit_review import _submit_scientific_review, _recover_submission
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_rebuttable_review import _reviewer, _subject, _prior, _context


def _task(tmp_path, *, context=None, targets=None):
    author = _bound_author(tmp_path)
    subject = _subject(author, "complete_review_subject", context=context, targets=targets)
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    reviewer.hook_state["_current_tool_call_id_being_executed"] = "complete-review-call"
    return author, reviewer, subject


def test_json_encoded_opinion_keeps_raw_identity_and_actual_subject(tmp_path):
    """Production calls supplied this field as JSON text instead of an object."""
    _, reviewer, subject = _task(tmp_path)
    raw = json.dumps({"summary": "Actual scoped observations, not a scientific quality fixture score.",
        "verdict": "major_concerns", "review_subject": {"artifact_id": "caller-forged-subject"}})
    result = asyncio.run(execute("submit_scientific_review", reviewer, review=raw))
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    metadata = record["metadata"]
    assert metadata["review_subject"]["artifact_id"] == subject["id"]
    identity = metadata["composition_request_identity"]
    expected = json.dumps({"artifact_under_review": "", "review": raw}, sort_keys=True,
        ensure_ascii=False, separators=(",", ":")).encode()
    assert identity["arguments_sha256"] == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("raw", ['', '[]', '"plain text"', '{}', '{"summary": ""}'])
def test_json_transport_does_not_invent_an_opinion(tmp_path, raw):
    _, reviewer, _ = _task(tmp_path)
    result = asyncio.run(execute("submit_scientific_review", reviewer, review=raw))
    assert result["status"] == "error", result
    assert not reviewer.list_artifacts("review_critique", own_only=True)


def test_optional_decisions_do_not_request_hidden_legacy_tools(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    result = asyncio.run(execute("submit_scientific_review", reviewer,
        review={"summary": "A scoped opinion without an overall verdict or scheduler recommendation."}))
    assert result["status"] == "success", result
    advisories = " ".join(result.get("advisories") or [])
    assert "set_verdict" not in advisories
    assert "set_recommended_action" not in advisories
    assert "不代表全文通过" in advisories


def test_one_submission_binds_host_identity_pdf_and_concern_references_without_scores(tmp_path):
    author, reviewer, subject = _task(tmp_path)
    source = author.project_worktree / "sources" / "observations.txt"
    source.write_text("Four independent specimens; one measurement each.\n")
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "Fixture opinion: the intended population must be made explicit; this tests recording, not science quality.",
        "verdict": "major_concerns", "review_scope": "One explicit population statement.",
        "concerns": [{"severity": "major", "title": "Population needs explanation", "description": "State the actual independent unit.",
                      "references": [{"path": str(source), "location": "line 1"}]}],
        "recommended_action": {"action": "revise"}, "unverified_checks": ["Other claims were not assessed."]}))
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(record["content"])
    assert native["review_subject"]["artifact_id"] == subject["id"]
    assert native["review_subject"]["pdf_variant_sha256"]["primary"]
    assert native["_composed_by"] == "compose_review_critique"
    assert record["produced_by_run_id"] == reviewer.run_id and record["produced_by_node_type"] == "_reviewer"
    assert record["metadata"]["composition_mode"] == "single_submission"
    assert record["metadata"]["composition_tool_call_id"] == "complete-review-call"
    assert "per_dimension_scores" not in native and native["confidence"] is None
    assert native["concerns"][0]["references"][0]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert not validate_review_references(reviewer, native)
    source.write_text("Changed observation record.\n")
    assert validate_review_references(reviewer, native)


def test_reassessing_revised_evidence_keeps_historical_and_current_citations_separate(tmp_path):
    from core.research_workspace import observe_review, read_issue
    from nodes.writing.tests.test_rebuttable_review import _call, _finish
    author, peer, _ = _task(tmp_path)
    source = author.project_worktree / "sources" / "calculation.py"
    source.write_text("scale = 2")
    first = asyncio.run(execute("submit_scientific_review", peer, review={
        "summary": "Recheck the scale", "verdict": "major_concerns",
        "concerns": [{"severity": "major", "title": "Scale", "description": "Inspect the conversion",
                      "references": [{"path": str(source), "location": "line 1"}]}]}))
    context = _context(author, first["artifact_id"])
    original = context["prior_concerns"][0]["references"]
    source.write_text("scale = 3")
    subject = _subject(author, "updated_manuscript", context=context)
    reader = _reviewer(author)
    assessed = _call(reader, "record_revision_assessments", artifact_under_review=subject["id"],
        revision_assessments=[{"prior_concern_id": "C1", "disposition": "maintained",
            "rationale": "The scale changed but still disagrees with the measurement definition",
            "references": [{"path": str(source), "location": "line 1"}]}])
    assert assessed["status"] == "success", assessed
    critique_id, record, native = _finish(reader, subject)
    current = native["revision_review"]["assessments"][0]["references"]
    assert native["concerns"][0]["references"] == current != original
    assert not validate_review_references(author, native)
    # Actual old builders copied the prior file identity beside the new judgment.
    legacy = copy.deepcopy(native)
    legacy["concerns"][0]["references"] = original
    assert not validate_review_references(author, legacy)
    keys = observe_review(author, critique_id, record["content_hash"], legacy)
    ref, = read_issue(author, next(iter(keys.values())))["references"]
    assert ref["current_sha256"] == ref["sha256"] == current[0]["sha256"]
    damaged = copy.deepcopy(legacy)
    damaged["concerns"][0]["revision_origin"]["prior_concern_hash"] = "wrong"
    assert validate_review_references(author, damaged)
    source.write_text("scale = 4")
    assert validate_review_references(author, legacy)


def test_analysis_can_read_referees_pixel_observation_beside_a_conflicting_opinion(tmp_path):
    from core.research_workspace import observe_review
    from nodes.writing.tools.w_claims import read_claim_context
    author, reviewer, _ = _task(tmp_path)
    source = author.project_worktree / "sources" / "plot.png"
    source.write_bytes(b"archived plot bytes")
    file_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    observed = {"inspection_id": "pixel-1", "visual_status": "observed", "completed": True,
                "source_path": str(source), "source_sha256": file_hash, "observations": "Markers are near 0.1.",
                "images": [{"page": None, "crop": [0, 0, 1, 0.5], "pixel_sha256": "observed crop"}]}
    reviewer.hook_state["visual_source_inspections"] = [observed, {**observed, "completed": False},
                                                        {**observed, "source_sha256": "a" * 64}]
    reply = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "Interpretation of the plot", "verdict": "major_concerns", "concerns": [
            {"title": "Markers are near 1.1.", "severity": "major",
             "references": [{"path": str(source), "location": "panel a"}]}]}))
    identifier = reply["artifact_id"]
    record = reviewer.read_artifact(identifier)
    keys = observe_review(author, identifier, record["content_hash"], json.loads(record["content"]))
    author.node_type = "analysis"
    key = next(iter(keys.values()))
    result = read_claim_context(author, issue_key=key)
    reading, = result["reviewer_pixel_readings"]
    assert "1.1" in result["issue"]["account"] and reading["observation"] == "Markers are near 0.1."
    assert reading["critique_version"] == record["version"] and reading["images"][0]["crop"] == [0, 0, 1, 0.5]
    source.write_bytes(b"new plotted version")
    historical, = read_claim_context(author, issue_key=key)["reviewer_pixel_readings"]
    assert historical["source"]["current_sha256"] != historical["source"]["sha256"] == file_hash


def test_unresolvable_citation_preserves_other_sources_and_scientific_objections(tmp_path):
    _, reviewer, subject = _task(tmp_path)
    source = Path(reviewer.project_worktree) / "observation.txt"
    source.write_text("Two actual observations.\n")
    missing = {"path": "missing-measurements.tsv", "location": "rows 3–5"}
    directory = {"path": str(source.parent), "location": "study folder"}
    valid = {"path": str(source), "location": "line 1"}
    review = {"summary": "The population and interpretation both need revision.",
              "verdict": "major_concerns", "concerns": [
                  {"title": "Population", "severity": "major", "references": [missing, valid, directory]},
                  {"title": "Interpretation", "severity": "major", "references": [valid]}]}
    reply = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    assert reply["status"] == "success", reply
    native = json.loads(reviewer.read_artifact(reply["artifact_id"])["content"])
    assert [c["title"] for c in native["concerns"]] == ["Population", "Interpretation"]
    assert native["review_subject"]["artifact_id"] == subject["id"]
    assert [c["references"] for c in native["concerns"]] == [[{
        **valid, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}]] * 2
    observations = native["unbound_observations"]
    assert [(r["concern_id"], r["requested_observation"]) for r in observations] == [
        (native["concerns"][0]["concern_id"], missing), (native["concerns"][0]["concern_id"], directory)]
    assert all(r["status"] == "unverified" for r in observations)
    assert not validate_review_references(reviewer, native)
    source.write_text("Changed evidence.\n")
    assert validate_review_references(reviewer, native)


def test_default_model_surface_is_complete_review_while_old_checkpoint_api_still_executes(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    harness = load_harness("_reviewer")
    visible = {tool.name for tool in list_tools_for_node("_reviewer", harness.tools, state=reviewer)}
    assert "submit_scientific_review" in visible and "compose_review_critique" not in visible
    old = asyncio.run(execute("compose_review_critique", reviewer, action="add_strength", text="A real saved compatibility observation."))
    assert old["status"] == "success"


@pytest.mark.parametrize("mode", ["prose", "encoded", "damaged_after_summary"])
def test_original_wire_review_preserves_opinion_and_recovery_without_guessing_decisions(tmp_path, mode):
    _, reviewer, subject = _task(tmp_path)
    reviewer._tool_dispatches = {"complete-review-call": "original-native-dispatch"}
    summary = 'The displayed line for panel "b" uses different units from the original observations.'
    structured = {"summary": summary, "verdict": "major_concerns", "recommended_action": {"action": "revise"}}
    encoded = json.dumps(structured)
    argument = {"prose": summary, "encoded": encoded, "damaged_after_summary": encoded[:-1]}[mode]
    reply = asyncio.run(execute("submit_scientific_review", reviewer, review=argument))
    assert reply["status"] == "success", reply
    record = reviewer.read_artifact(reply["artifact_id"])
    opinion = json.loads(record["content"])
    assert opinion["summary"] == summary and opinion["review_subject"]["artifact_id"] == subject["id"]
    assert opinion["verdict"] == ("major_concerns" if mode == "encoded" else None)
    if mode == "damaged_after_summary":
        assert reply["saved_scope"] == "opening_summary"
        assert not opinion["recommended_action"]
        assert opinion["unbound_observations"][0]["requested_observation"] == argument
    recovered = asyncio.run(_recover_submission({"review": argument}, state=reviewer, tool_call_id="complete-review-call"))
    assert recovered["result"]["artifact_id"] == reply["artifact_id"]
    # Semantically similar typed data are not the original wire operation.
    assert asyncio.run(_recover_submission({"review": structured}, state=reviewer, tool_call_id="complete-review-call")) is None


def test_incomplete_summary_cannot_be_promoted_to_a_scientific_opinion(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    reply = asyncio.run(execute("submit_scientific_review", reviewer, review='{"summary": "The opening words'))
    assert reply["status"] == "error" and not reviewer.list_artifacts("review_critique", own_only=True)


def test_serialized_native_reference_list_still_requires_actual_project_sources(tmp_path):
    from core.review_revision import capture_references
    author, reviewer, _ = _task(tmp_path)
    source = author.project_worktree / "sources" / "raw.txt"
    source.write_text("time, displacement\n1, 2\n")
    references = [{"path": str(source), "location": "row 2"}]
    assert capture_references(reviewer, json.dumps(references)) == capture_references(reviewer, references)
    source.unlink()
    with pytest.raises(ValueError, match="missing"):
        capture_references(reviewer, json.dumps(references))


def test_unknown_optional_claim_does_not_roll_back_the_complete_opinion(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    asyncio.run(_compose_review_critique(reviewer, "add_concern", severity="major", title="Preserve prior draft finding"))
    before = copy.deepcopy(reviewer.hook_state[_DRAFT_KEY])
    result = asyncio.run(_submit_scientific_review(reviewer, review={"summary": "New proposed opinion.",
        "concerns": [{"severity": "minor", "title": "A proposed change"}],
        "claim_checks": [{"target_id": "not-an-actual-target", "status": "supported", "rationale": "Not a real target"}]}))
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(record["content"])
    assert native["summary"] == "New proposed opinion."
    assert not native["final_claim_checks"]
    assert native["unbound_observations"][0]["requested_observation"]["target_id"] == "not-an-actual-target"
    assert native["unbound_observations"][0]["status"] == "unverified"
    assert any(row["title"] == before["concerns"][0]["title"] for row in native["concerns"])


def test_complete_project_opinion_does_not_request_optional_numeric_scores(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    reviewer.hook_state["node_inputs"]["source_node_type"] = "_project"
    result = asyncio.run(_submit_scientific_review(reviewer, review={
        "summary": "Existing observations do not establish the mechanism; next study should discriminate alternatives.",
        "project_synthesis": {"project_verdict": "iterate", "mode": "research",
            "user_requirement_summary": "Assess what the supplied evidence establishes.",
            "current_state_summary": "The mechanism is unverified; no numeric quality score was assigned."}}))
    assert result["status"] == "success", result
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert native["scope"] == "project_synthesis" and native["scores"] == {}
    assert not any("缺 scores" in item for item in native["advisories"])


def test_approve_cannot_silently_close_a_previous_major_concern(tmp_path):
    author = _bound_author(tmp_path)
    prior, _, _ = _prior(author)
    subject = _subject(author, "new_review_subject", context=_context(author, prior))
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"], "source_node_type": "writing"}
    result = asyncio.run(_submit_scientific_review(reviewer, review={
        "summary": "The current requested passage was read; the earlier denominator concern was not rechecked.",
        "verdict": "approve", "recommended_action": {"action": "proceed"}}))
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(record["content"])
    assert record["metadata"]["review_incomplete"]
    assert native["revision_review"]["missing_required"] == ["C1"]
    assert not native["revision_review"]["assessments"]


def test_recovery_returns_the_original_saved_opinion_without_minting_another_version(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    review = {"summary": "The examined claim remains unverified; this is a saved opinion without a numeric score."}
    first = asyncio.run(_submit_scientific_review(reviewer, review))
    recovered = asyncio.run(_recover_submission({"review": review}, state=reviewer, tool_call_id="complete-review-call"))
    assert recovered["result"]["artifact_id"] == first["artifact_id"]
    assert reviewer.read_artifact(first["artifact_id"])["version"] == 1
    assert recovered["result"]["recovered_original_submission"]


def test_recovering_an_earlier_call_cannot_overwrite_a_later_actual_opinion(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    first_review = {"summary": "The first actual opinion, with its original unverified scope."}
    first = asyncio.run(_submit_scientific_review(reviewer, first_review))
    reviewer.hook_state["_current_tool_call_id_being_executed"] = "later-opinion-call"
    second = asyncio.run(_submit_scientific_review(reviewer, {"summary": "A distinct later opinion."}))
    assert second["artifact_id"] != first["artifact_id"]
    recovered = asyncio.run(_recover_submission({"review": first_review}, state=reviewer, tool_call_id="complete-review-call"))
    assert recovered["result"]["artifact_id"] == first["artifact_id"]
    assert reviewer.read_artifact(second["artifact_id"])["version"] == 1


@pytest.mark.parametrize("same_review", [False, True])
def test_a_reused_provider_id_in_a_later_turn_cannot_return_an_old_submission(tmp_path, same_review):
    _, reviewer, _ = _task(tmp_path)
    first_review = {"summary": "First recorded opinion."}
    reviewer.hook_state["_current_turn"] = 1
    first = asyncio.run(_submit_scientific_review(reviewer, first_review))
    reviewer.hook_state["_current_turn"] = 2
    second_review = first_review if same_review else {"summary": "A later opinion with a newly discovered error.",
        "concerns": [{"severity": "major", "title": "New actual finding"}]}
    # The provider may reuse this already-answered alias; the host frame and
    # actual arguments distinguish its separate real invocation.
    second = asyncio.run(_submit_scientific_review(reviewer, second_review))
    assert second["status"] == "success" and second["artifact_id"] != first["artifact_id"]
    current = asyncio.run(_recover_submission({"review": second_review}, state=reviewer, tool_call_id="complete-review-call"))
    assert current["result"]["artifact_id"] == second["artifact_id"]
    if not same_review:
        wrong = asyncio.run(_recover_submission({"review": first_review}, state=reviewer, tool_call_id="complete-review-call"))
        assert wrong is None
    reviewer.hook_state["_current_turn"] = 1
    original = asyncio.run(_recover_submission({"review": first_review}, state=reviewer, tool_call_id="complete-review-call"))
    assert original["result"]["artifact_id"] == first["artifact_id"]


def test_dispatcher_anchor_distinguishes_real_invocations_and_survives_recovery_turn_reset(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    call_id = "complete-review-call"
    review = {"summary": "Same supplied opinion on two distinct real host invocations."}
    reviewer._tool_dispatches = {call_id: "original-host-dispatch"}
    reviewer.hook_state["_current_turn"] = 12
    first = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    native = reviewer.read_artifact(first["artifact_id"])
    assert native["metadata"]["composition_request_identity"]["dispatch_anchor"] == "original-host-dispatch"
    # The normal dispatcher restores this anchor before recovery; loop turn1
    # on restart is not a new tool invocation or a second scientific opinion.
    reviewer.hook_state["_current_turn"] = 1
    recovered = asyncio.run(_recover_submission({"review": review}, state=reviewer, tool_call_id=call_id))
    assert recovered["result"]["artifact_id"] == first["artifact_id"]
    reviewer._tool_dispatches[call_id] = "separate-later-host-dispatch"
    assert asyncio.run(_recover_submission({"review": review}, state=reviewer, tool_call_id=call_id)) is None
    second = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    assert second["artifact_id"] != first["artifact_id"]


@pytest.mark.parametrize("changed", ["subject_version", "pdf_bytes"])
def test_new_invocation_cannot_borrow_a_review_of_a_changed_subject(tmp_path, changed):
    author, reviewer, subject = _task(tmp_path)
    metadata = author.read_artifact(subject["id"])["metadata"]
    review = {"summary": "A saved opinion, not an approval of later object versions."}
    reviewer._tool_dispatches = {"complete-review-call": "original-host-dispatch"}
    first = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    if changed == "subject_version":
        newer = author.save_artifact("manuscript", "complete_review_subject", "A different actual subject version.",
                                     metadata=metadata)
        assert newer["id"] == subject["id"] and newer["version"] > subject["version"]
    else:
        from pathlib import Path
        pdf = Path(metadata["pdf_path"])
        pdf.write_bytes(pdf.read_bytes() + b" changed PDF bytes")
    # The already accepted original operation remains recoverable as an old
    # recorded result. It does not reassess the subsequently changed object.
    original = asyncio.run(_recover_submission({"review": review}, state=reviewer,
        tool_call_id="complete-review-call"))["result"]
    assert original["artifact_id"] == first["artifact_id"]
    assert original["recorded_review_subject"]["version"] == subject["version"]
    assert original["current_subject_revalidated"] is False
    reviewer._tool_dispatches["complete-review-call"] = "new-real-invocation"
    assert asyncio.run(_recover_submission({"review": review}, state=reviewer,
        tool_call_id="complete-review-call")) is None
    assert reviewer.read_artifact(first["artifact_id"])["version"] == 1


@pytest.mark.parametrize("changed", ["subject_version", "pdf_bytes"])
@pytest.mark.parametrize("unbound_annotations", [False, True, "auxiliary", "bad_optional", "questions", "json_transport"])
def test_core_recovery_returns_already_saved_opinion_after_lost_result_and_later_changes(tmp_path, monkeypatch, changed, unbound_annotations):
    from pathlib import Path
    from core import child_dispatch, tool_registry
    from core.agent_loop import run_loop, load_messages_checkpoint
    from core.conversation_store import dispatch_anchors, reconcile_reentrant_calls, unresolved_tool_calls
    from core.harness import NodeHarness
    from core.llm import LLMMessage, LLMResponse

    author, reviewer, subject = _task(tmp_path)
    source_record = author.read_artifact(subject["id"])
    real_execute = tool_registry.execute
    dispatched = []
    review = {"summary": "Saved fixture opinion before result/checkpoint loss."}
    if unbound_annotations == "questions":
        review["question_findings"] = [{"question_id": "no-such-question", "question_status": "verified",
                                         "question_finding": "Original optional observation, not a bound finding."}]
    elif unbound_annotations == "bad_optional":
        review["verdict"] = "not-a-native-verdict"
        review["recommended_action"] = {"action": "not-a-native-action"}
    elif unbound_annotations == "auxiliary":
        review["rubric_source"] = {"owner_spec_loaded": "not-a-host-credential", "stamped_by": "model"}
        review["extra_observation"] = "Original auxiliary wording retained, not silently removed."
    elif unbound_annotations == "json_transport":
        pass
    elif unbound_annotations:
        review["revision_assessments"] = [{"prior_concern_id": key, "disposition": "resolved",
            "rationale": f"An external report's {key}; no native prior binding exists."} for key in ("C1", "C2")]

    wire_review = json.dumps(review) if unbound_annotations == "json_transport" else review

    class ProcessLoss(BaseException):
        pass

    class OneOpinion:
        model = "scripted-no-network"

        async def chat(self, messages, **kwargs):
            return LLMResponse(content="", finish_reason="tool_calls", usage={"total_tokens": 1}, tool_calls=[{
                "id": "complete-review-call", "type": "function", "function": {"name": "submit_scientific_review",
                "arguments": json.dumps({"review": wire_review})}}])

    async def lose_result(name, state, **arguments):
        result = await real_execute(name, state, **arguments)
        if name == "submit_scientific_review":
            assert result["status"] == "success", result
            dispatched.append(result["artifact_id"])
            raise ProcessLoss()  # typed write happened; tool_result never reached the loop.
        return result

    monkeypatch.setattr(tool_registry, "execute", lose_result)
    harness = NodeHarness(node_type="_reviewer", system_prompt="Lifecycle fixture, no scientific quality assertion.",
        tools=["submit_scientific_review"], max_turns=3, post_run_flow="none", kb_query="_disable")
    with pytest.raises(ProcessLoss):
        asyncio.run(run_loop(harness, reviewer, [LLMMessage(role="user", content="Record the fixture opinion.")], OneOpinion()))
    [original_id] = dispatched
    original = reviewer.read_artifact(original_id)
    original_subject = json.loads(original["content"])["review_subject"]
    if unbound_annotations:
        native = json.loads(original["content"])
        if unbound_annotations == "json_transport":
            assert native["summary"] == review["summary"]
        elif unbound_annotations == "questions":
            assert [row["requested_observation"] for row in native["unbound_observations"]] == review["question_findings"]
            assert native["question_findings"] == []
        elif unbound_annotations == "bad_optional":
            assert [row["requested_observation"] for row in native["unbound_observations"]] == [
                review["verdict"], review["recommended_action"]]
            assert native["verdict"] is None and native["recommended_action"] == {}
        elif unbound_annotations == "auxiliary":
            assert [row["requested_observation"] for row in native["unbound_observations"]] == [
                {"rubric_source": review["rubric_source"]}, {"extra_observation": review["extra_observation"]}]
            assert native["rubric_source"]["stamped_by"] == "framework"
        else:
            assert [row["requested_observation"] for row in native["unbound_observations"]] == review["revision_assessments"]
        raw = json.dumps({"artifact_under_review": "", "review": wire_review}, sort_keys=True,
                         ensure_ascii=False, separators=(",", ":")).encode()
        assert original["metadata"]["composition_request_identity"]["arguments_sha256"] == hashlib.sha256(raw).hexdigest()
    if changed == "subject_version":
        author.save_artifact("manuscript", "complete_review_subject", "Legitimate subsequent revised subject.",
                             metadata=source_record["metadata"])
    else:
        pdf = Path(source_record["metadata"]["pdf_path"])
        pdf.write_bytes(pdf.read_bytes() + b" later PDF revision")
    messages, _ = load_messages_checkpoint(reviewer)
    saved = child_dispatch.checkpoint(reviewer)
    reviewer._tool_dispatches = dispatch_anchors(saved)  # Same Core restoration used by run_loop.
    reviewer.hook_state["_current_turn"] = 1
    assert unresolved_tool_calls(messages) == {"complete-review-call": "submit_scientific_review"}
    asyncio.run(reconcile_reentrant_calls(reviewer, messages, turn=1))
    assert not unresolved_tool_calls(messages)
    recovered = json.loads(next(message.content for message in messages if message.role == "tool"))
    assert recovered["artifact_id"] == original_id and recovered["artifact_version"] == original["version"]
    assert recovered["recorded_review_subject"] == original_subject
    assert recovered["current_subject_revalidated"] is False
    assert dispatched == [original_id] and len(reviewer.artifact_versions(original_id)) == 1
    assert reviewer.read_artifact(original_id)["content_hash"] == original["content_hash"]


@pytest.mark.parametrize("bad_optional", [False, True])
def test_normal_writing_dispatch_collects_one_complete_native_opinion(tmp_path, monkeypatch, bad_optional):
    """Normal run_node/agent/tools/typed ledger, scripted provider only.

    This proves lifecycle and identity, not paper-writing quality.
    """
    from core.llm import LLMResponse
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tests.test_project_native_review import _NativeReviewerScript
    from nodes.writing.tools import w_referee, w_deliver

    author = _bound_author(tmp_path)
    _rendered(author)

    class CompleteOpinion(_NativeReviewerScript):
        async def chat(self, messages, **kwargs):
            self.seen_tools.update((tool.get("function") or {}).get("name") for tool in kwargs.get("tools") or [])
            if self.step == 0:
                self.subject_id = author.hook_state["writing_active_review"]["subject_artifact_id"]
                return self._call("read_artifact", artifact_id=self.subject_id)
            if self.step == 1:
                last = next(m for m in reversed(messages) if m.role == "tool")
                assert json.loads(last.content)["status"] == "success"
                subject = author.read_artifact(self.subject_id)
                checks = [{"target_id": row.get("target_id") or row.get("id"), "status": "unverified",
                    "rationale": "Contract fixture: recording an unknown, not certifying scientific truth."}
                    for row in subject["metadata"].get("final_claim_targets") or []]
                return self._call("submit_scientific_review", review={
                    "summary": "This lifecycle fixture read the supplied subject; its scientific conclusions remain unverified.",
                    "rubric_source": {"stamped_by": "model", "owner_spec_loaded": "self-reported"},
                    "verdict": "not-a-native-verdict" if bad_optional else "approve_with_revisions",
                    "recommended_action": {"action": "not-a-native-action" if bad_optional else "revise"},
                    "concerns": [{"severity": "critical", "description": "Fixture scope remains scientifically unverified."}] if bad_optional else [],
                    "claim_checks": checks, "unverified_checks": ["No real scientific or visual assessment in this scripted fixture."]})
            last = next(m for m in reversed(messages) if m.role == "tool")
            assert json.loads(last.content)["status"] == "success", last.content
            return LLMResponse(content="Actual opinion saved; unverified scope retained.", tool_calls=[],
                               finish_reason="stop", usage={"total_tokens": 1})

    script = CompleteOpinion(author)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = asyncio.run(w_referee._referee_review(author))
    assert result["status"] == "success", result
    assert "submit_scientific_review" in script.seen_tools
    assert "compose_review_critique" not in script.seen_tools
    critique = author.read_artifact(result["critique_artifact_id"])
    assert critique["produced_by_run_id"] == result["reviewer_run_id"]
    assert critique["metadata"]["composition_mode"] == "single_submission"
    assert critique["version"] == 1
    native = json.loads(critique["content"])
    assert native["final_claim_coverage"]["unchecked"] == []
    assert "per_dimension_scores" not in native
    assert native["rubric_source"]["stamped_by"] == "framework"
    assert native["unbound_observations"][0]["requested_observation"]["rubric_source"]["stamped_by"] == "model"
    submitted = asyncio.run(w_deliver._submit_manuscript(author))
    assert submitted["status"] == "success", submitted
    assert submitted["known_gaps"]  # unverified remains visible; it is no finish veto.
    if bad_optional:
        from shared.tools.library.decision_package import _present_decision_package
        assert native["verdict"] is None and native["recommended_action"] == {}
        assert result["unbound_observations"] == native["unbound_observations"]
        # Existing owned legacy decisions may consume this real saved opinion;
        # normal production does not acquire a new decision/approval stage.
        author.hook_state["pending_post_node_flow"] = [{
            "producing_node": "writing", "producing_run_id": author.run_id,
            "review_state": "done", "decision_state": "pending",
            "review_critique_artifact_id": result["critique_artifact_id"]}]
        package = asyncio.run(_present_decision_package(author, source_node_type="writing",
            producing_run_id=author.run_id, review_critique_artifact_id=result["critique_artifact_id"]))
        assert package["status"] == "success", package
        prompt = package["context"]
        assert native["summary"] in prompt
        assert "not-a-native-verdict" in prompt and "not-a-native-action" in prompt
        assert "意见已保存" in prompt and "Recommended: unknown" in prompt
        assert "Fixture scope remains scientifically unverified." in prompt
        assert native["concerns"][0]["severity"] == "critical"
        assert not package["offer"]["facts"]["reviewFailed"]
        assert package["offer"]["recommended_choice_id"] is None


@pytest.mark.parametrize("field", ["producer_run_id", "review_subject", "visual_inspections"])
def test_host_identity_or_visual_receipts_cannot_be_overridden_by_auxiliary_data(tmp_path, field):
    _, reviewer, _ = _task(tmp_path)
    result = asyncio.run(_submit_scientific_review(reviewer, {"summary": "Actual opinion", field: "self-signed"}))
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(record["content"])
    assert record["produced_by_run_id"] == reviewer.run_id
    assert native.get(field) != "self-signed"
    assert native["unbound_observations"][0]["requested_observation"] == {field: "self-signed"}
    assert native["unbound_observations"][0]["status"] == "unverified"


def test_unknown_nested_auxiliary_preserves_raw_arguments_and_real_canonical_concern(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    reviewer._tool_dispatches = {"complete-review-call": "original-auxiliary-host-dispatch"}
    review = {"summary": "The actual scientific criticism remains intact.", "verdict": "major_concerns",
        "rubric_source": {"stamped_by": "model"},
        "concerns": [{"severity": "major", "title": "The comparison is conditional", "description": "Actual fixture reasoning.",
                      "extra_note": {"original": "A non-authoritative auxiliary remark"}}]}
    original = copy.deepcopy(review)
    result = asyncio.run(execute("submit_scientific_review", reviewer, review=review))
    assert result["status"] == "success", result
    native = json.loads(reviewer.read_artifact(result["artifact_id"])["content"])
    assert review == original
    assert native["concerns"][0]["severity"] == "major"
    assert "extra_note" not in native["concerns"][0]
    assert [row["path"] for row in native["unbound_observations"]] == [
        "review.rubric_source", "review.concerns[0].extra_note"]
    assert "不需要" in result["hint"]
    assert asyncio.run(_recover_submission({"review": original}, state=reviewer,
        tool_call_id="complete-review-call"))["result"]["artifact_id"] == result["artifact_id"]
    without_extras = {"summary": review["summary"], "verdict": review["verdict"],
        "concerns": [{k: v for k, v in review["concerns"][0].items() if k != "extra_note"}]}
    assert asyncio.run(_recover_submission({"review": without_extras}, state=reviewer,
        tool_call_id="complete-review-call")) is None


def test_known_bad_value_is_not_silently_reinterpreted_as_a_valid_scientific_verdict(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    result = asyncio.run(execute("submit_scientific_review", reviewer, review={
        "summary": "This complete opinion carries an invalid known canonical value.",
        "verdict": "not-a-native-verdict", "rubric_source": {"stamped_by": "model"}}))
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(record["content"])
    assert native["summary"].startswith("This complete opinion")
    assert native["verdict"] is None and native["recommended_action"] == {}
    assert record["metadata"]["review_incomplete"]
    assert any(row["path"] == "review.verdict" and row["requested_observation"] == "not-a-native-verdict"
               for row in native["unbound_observations"])


@pytest.mark.parametrize("optional", [
    {"review_scope": False}, {"unverified_checks": "Not all claims examined."},
    {"concerns": [{"severity": "high", "title": "Preserve these exact scientific words."}]},
    {"concerns": [{"severity": "high", "title": "Preserve these exact scientific words.",
                   "extra_context": {"observation": "Keep the entire original row."}}]},
    {"concerns": ["A real observation with an unsupported row shape."]},
    {"recommended_action": {"action": "recheck"}},
    {"recommended_action": {"action": "redirect_upstream"}},
    {"recommended_action": {"action": "redirect_upstream", "target_node": "not_an_actual_node"}},
    {"strengths": ["A valid independent observation.", {"unexpected": "Preserve this."}]},
])
def test_optional_bad_units_save_as_exact_unverified_data_without_inheriting_old_approval(tmp_path, optional):
    _, reviewer, _ = _task(tmp_path)
    asyncio.run(_compose_review_critique(reviewer, "set_verdict", verdict="approve", summary="Earlier staged words."))
    asyncio.run(_compose_review_critique(reviewer, "set_verdict", review_scope="Earlier staged scope."))
    asyncio.run(_compose_review_critique(reviewer, "set_recommended_action", recommended_action="proceed"))
    original = {"summary": "Current actual opinion; its unexamined science remains unknown.", **copy.deepcopy(optional)}
    untouched = copy.deepcopy(original)
    result = asyncio.run(execute("submit_scientific_review", reviewer, review=original))
    assert result["status"] == "success", result
    assert original == untouched
    record = reviewer.read_artifact(result["artifact_id"])
    native = json.loads(record["content"])
    assert native["summary"] == original["summary"]
    assert native["verdict"] is None and native["recommended_action"] == {}
    assert native["review_scope"] == ""  # Earlier coverage cannot become this new opinion's coverage.
    assert record["metadata"]["review_incomplete"]
    assert native["unbound_observations"]
    assert all(row["status"] == "unverified" for row in native["unbound_observations"])
    assert native["prior_staged_decisions"][-1]["values"]["verdict"] == "approve"
    assert native["prior_staged_decisions"][-1]["values"]["recommended_action"]["action"] == "proceed"
    assert native["prior_staged_decisions"][-1]["values"]["summary"] == "Earlier staged words."
    assert not native["concerns"]
    if "strengths" in optional:
        assert native["strengths"] == ["A valid independent observation."]
    if "concerns" in optional:
        assert any(row["requested_observation"] == optional["concerns"][0]
                   for row in native["unbound_observations"])


def test_a_new_summary_does_not_reuse_the_previous_saved_approve(tmp_path):
    _, reviewer, _ = _task(tmp_path)
    first = asyncio.run(_submit_scientific_review(reviewer, {"summary": "Earlier independent opinion.",
        "verdict": "approve", "recommended_action": {"action": "proceed"}}))
    reviewer.hook_state["_current_tool_call_id_being_executed"] = "new-summary-call"
    second = asyncio.run(execute("submit_scientific_review", reviewer,
        review={"summary": "A new observation without an overall scientific conclusion."}))
    assert first["artifact_id"] != second["artifact_id"]
    native = json.loads(reviewer.read_artifact(second["artifact_id"])["content"])
    assert native["verdict"] is None and native["recommended_action"] == {}
    assert reviewer.read_artifact(first["artifact_id"])["version"] == 1
    assert json.loads(reviewer.read_artifact(first["artifact_id"])["content"])["verdict"] == "approve"


def test_genuine_fallback_fragment_stays_distinct_from_a_saved_single_submission(tmp_path):
    from shared.tools.library.decision_package import _present_decision_package, _saved_single_submission
    author, reviewer, subject = _task(tmp_path)
    asyncio.run(_compose_review_critique(reviewer, "set_verdict", summary="Actually staged partial observations."))
    result = asyncio.run(_compose_review_critique(reviewer, "finalize", name="actual_fallback_fragment",
        artifact_under_review=subject["id"], source_node_type="writing"))
    record = reviewer.read_artifact(result["artifact_id"])
    assert not _saved_single_submission(record, json.loads(record["content"]))
    author.hook_state["pending_post_node_flow"] = [{"producing_node": "writing", "producing_run_id": author.run_id,
        "review_state": "done", "decision_state": "pending", "review_critique_artifact_id": result["artifact_id"]}]
    package = asyncio.run(_present_decision_package(author, source_node_type="writing",
        producing_run_id=author.run_id, review_critique_artifact_id=result["artifact_id"]))
    assert package["status"] == "success", package
    assert package["offer"]["facts"]["reviewFailed"]
    assert package["offer"]["recommended_choice_id"] == "retry_reviewer"
    assert "框架兜底" in package["context"]


@pytest.mark.parametrize("summary", [None, "", " \n "])
def test_optional_salvage_never_invents_a_missing_scientific_opinion(tmp_path, summary):
    _, reviewer, _ = _task(tmp_path)
    result = asyncio.run(execute("submit_scientific_review", reviewer,
        review={"summary": summary, "verdict": "not-a-native-verdict"}))
    assert result["status"] == "error", result
    assert not reviewer.list_artifacts("review_critique", own_only=True)


def test_saved_opinion_exception_requires_actual_binding_and_intact_bytes(tmp_path):
    from shared.tools.library.decision_package import _saved_single_submission
    _, reviewer, _ = _task(tmp_path)
    result = asyncio.run(execute("submit_scientific_review", reviewer,
        review={"summary": "An actual opinion without an overall verdict."}))
    record = reviewer.read_artifact(result["artifact_id"])
    payload = json.loads(record["content"])
    assert _saved_single_submission(record, payload)
    changed = copy.deepcopy(record)
    changed["content"] += " "
    assert not _saved_single_submission(changed, payload)
    changed = copy.deepcopy(record)
    changed["metadata"]["composition_request_identity"]["subject"] = {"artifact_id": "another-subject"}
    assert not _saved_single_submission(changed, payload)
    changed = copy.deepcopy(record)
    changed["metadata"] = "legacy metadata string"
    assert not _saved_single_submission(changed, payload)


def test_empty_manuscript_opinion_retry_exposes_small_call_without_creating_a_review(tmp_path):
    from core.llm import LLMResponse
    from core.loop_hooks import HookContext, get_loop_hook
    from types import SimpleNamespace
    import nodes._reviewer.hooks

    _, reviewer, _ = _task(tmp_path)
    ctx = HookContext(SimpleNamespace(), reviewer, [], 3)
    hook = get_loop_hook("reviewer_critique_lands")
    reviewer.hook_state["_finish_gate_used"] = True
    response = LLMResponse(content=None, reasoning_content="private thought", tool_calls=[], finish_reason="stop", usage={})
    hook.on_llm_response(ctx, response)
    note = hook.on_turn_start(ctx)[0].content
    assert "no public opinion or tool call" in note and "private thought" not in note
    assert not reviewer.list_artifacts("review_critique", own_only=True)
    hook.on_llm_response(ctx, LLMResponse(content="Visible text", tool_calls=[], finish_reason="stop", usage={}))
    assert hook.on_turn_start(ctx) is None
