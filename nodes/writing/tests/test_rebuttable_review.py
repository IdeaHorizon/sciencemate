"""Native revision dialogue contracts; these fixtures do not evaluate paper quality."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from core.review_revision import capture_references, prepare_revision_context, validate_review_references
from core.state import State
from nodes._reviewer.tools.critique_builder import _compose_review_critique as compose
from nodes.writing.tests.test_author_delivery import _rendered
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tools.w_common import manuscript_dir, paper_dir


def _call(state, action, **arguments):
    return asyncio.run(compose(state, action, **arguments))


def _reviewer(author):
    return State.new("_reviewer", author.root.parent, project_id=author.project_id,
                     session_id=author.session_id, project_worktree=author.project_worktree)


def _subject(author, name, *, scope=None, context=None, targets=None):
    render = _rendered(author)
    return author.save_artifact("manuscript", name, "Current complete fixture manuscript", metadata={
        "deliverable": False, "pdf_path": render["pdf_path"], "source_revision": render["source_revision"],
        "manuscript_scope": scope, "revision_context": context,
        "final_claim_targets": targets or []})


def _finish(reviewer, subject, name="fixture_review"):
    _call(reviewer, "set_verdict", verdict="approve", summary="Fixture judgment, not a scientific quality result")
    _call(reviewer, "set_recommended_action", recommended_action="proceed")
    result = _call(reviewer, "finalize", name=name, artifact_under_review=subject["id"], source_node_type="writing")
    assert result["status"] == "success", result
    record = reviewer.read_artifact(result["artifact_id"])
    return result["artifact_id"], record, json.loads(record["content"])


def _prior(author, *, name="prior_review", severity="major", scope=None):
    subject = _subject(author, name + "_subject", scope=scope)
    reviewer = _reviewer(author)
    result = _call(reviewer, "add_concern", severity=severity,
                   title="A comparison needs a denominator", description="Identify the population before interpreting a ratio")
    assert result["status"] == "success"
    critique_id, record, native = _finish(reviewer, subject, name)
    return critique_id, record, native


def _scope(author):
    return {"project_id": author.project_id, "session_id": author.session_id, "manuscript_path": "paper/manuscript"}


def _context(author, critique_id, *, response_path="", scope=None):
    return prepare_revision_context(author, scope=scope or _scope(author),
        snapshot_dir=paper_dir(author) / "review_snapshots" / "dialogue-fixture",
        previous_critique_id=critique_id, response_path=response_path)


def test_new_approve_cannot_erase_an_unreassessed_major_and_legacy_ids_stay_stable(tmp_path):
    author = _bound_author(tmp_path)
    critique_id, old_record, _ = _prior(author)
    # Exercise a genuine old native critique that predates concern_id fields.
    from core.artifact_capabilities import save_typed_artifact
    legacy = json.loads(old_record["content"])
    legacy["concerns"][0].pop("concern_id")
    old_record = save_typed_artifact(_reviewer(author), artifact_type="review_critique", name="legacy_review",
        content=json.dumps(legacy), metadata=old_record["metadata"])
    critique_id = old_record["id"]
    old_bytes = author.find_artifact_path(critique_id).read_bytes()
    context = _context(author, critique_id)
    assert context["required_concern_ids"] == ["C1"]
    subject = _subject(author, "revision_without_reassessment", context=context)
    _, record, native = _finish(_reviewer(author), subject)
    assert native["verdict"] == "approve"
    assert record["metadata"]["review_incomplete"] is True
    assert native["revision_review"]["missing_required"] == ["C1"]
    assert author.find_artifact_path(critique_id).read_bytes() == old_bytes


@pytest.mark.parametrize("second_round", ["missing", "maintained", "unverified", "legacy_missing"])
def test_three_real_rounds_keep_an_unresolved_major_with_its_original_binding(tmp_path, second_round):
    author = _bound_author(tmp_path)
    scope = _scope(author)
    first_id, first_record, _ = _prior(author, scope=scope)
    first_bytes = author.find_artifact_path(first_id).read_bytes()
    context = _context(author, first_id, scope=scope)
    subject = _subject(author, "second_subject", scope=scope, context=context)
    reviewer = _reviewer(author)
    if second_round in {"maintained", "unverified"}:
        checked = _call(reviewer, "record_revision_assessments", artifact_under_review=subject["id"],
            revision_assessments=[{"prior_concern_id": "C1", "disposition": second_round,
                                  "rationale": "The source still does not establish the intended population."}])
        assert checked["status"] == "success", checked
    second_id, second_record, second_native = _finish(reviewer, subject, "second_review")
    if second_round == "legacy_missing":
        from core.artifact_capabilities import save_typed_artifact
        # Genuine former builder output: missing_required was explicit but
        # concerns was empty. Preserve its real subject, producer and bytes.
        second_native["concerns"] = []
        legacy = save_typed_artifact(reviewer, artifact_type="review_critique", name="second_legacy_review",
            content=json.dumps(second_native), metadata=second_record["metadata"])
        second_id = legacy["id"]
    third_context = _context(author, second_id, scope=scope)
    assert len(third_context["required_concern_ids"]) == 1
    inherited = third_context["prior_concerns"][0]
    assert inherited["revision_origin"]["prior_critique"]["artifact_id"] == first_id
    assert inherited["revision_origin"]["prior_critique"]["content_hash"] == first_record["content_hash"]
    third_subject = _subject(author, "third_subject", scope=scope, context=third_context)
    _, third_record, third_native = _finish(_reviewer(author), third_subject, "third_review")
    assert third_record["metadata"]["review_incomplete"]
    assert third_native["revision_review"]["missing_required"] == third_context["required_concern_ids"]
    assert third_native["concerns"][0]["severity"] == "major"
    assert author.find_artifact_path(first_id).read_bytes() == first_bytes


@pytest.mark.parametrize("disposition", ["resolved", "withdrawn"])
def test_evidence_bound_resolution_does_not_reappear_as_unverified_in_round_three(tmp_path, disposition):
    author = _bound_author(tmp_path)
    first_id, _, _ = _prior(author)
    source = author.project_worktree / "sources" / "population.txt"
    source.write_text("The explicit population is four independently observed items.\n")
    subject = _subject(author, "resolved_second_subject", context=_context(author, first_id))
    reviewer = _reviewer(author)
    checked = _call(reviewer, "record_revision_assessments", artifact_under_review=subject["id"],
        revision_assessments=[{"prior_concern_id": "C1", "disposition": disposition,
            "rationale": "The original population is now explicitly identified; the old criticism no longer applies.",
            "references": [{"path": str(source), "location": "line 1"}]}])
    assert checked["status"] == "success", checked
    second_id, _, _ = _finish(reviewer, subject, "resolved_second_review")
    context = _context(author, second_id)
    assert not context["prior_concerns"] and not context["required_concern_ids"]


def test_new_c1_does_not_replace_a_different_unassessed_old_c1(tmp_path):
    author = _bound_author(tmp_path)
    first_id, _, _ = _prior(author)
    subject = _subject(author, "second_with_new_concern", context=_context(author, first_id))
    reviewer = _reviewer(author)
    _call(reviewer, "add_concern", severity="major", title="A distinct numerical inconsistency")
    second_id, _, native = _finish(reviewer, subject, "distinct_second_review")
    assert len(native["concerns"]) == 2
    assert len({row["concern_id"] for row in native["concerns"]}) == 2
    context = _context(author, second_id)
    assert len(context["required_concern_ids"]) == 2


def test_author_rebuttal_is_frozen_and_only_current_reviewer_can_withdraw_with_real_evidence(tmp_path):
    author = _bound_author(tmp_path)
    critique_id, _, _ = _prior(author)
    response = paper_dir(author) / "review_response.md"
    response.write_text("C1: rebut. The population is defined in sources/population.txt.\n")
    source = author.project_worktree / "sources" / "population.txt"
    source.write_text("The observed population contains four items; three satisfy the criterion.\n")
    context = _context(author, critique_id, response_path=str(response))
    frozen = context["author_response"]
    response.write_text("Changed after dispatch; this is not the response supplied to the reviewer.\n")
    assert hashlib.sha256(Path(frozen["snapshot_path"]).read_bytes()).hexdigest() == frozen["sha256"]
    subject = _subject(author, "revision_with_response", context=context)
    reviewer = _reviewer(author)
    denied = _call(reviewer, "record_revision_assessments", artifact_under_review=subject["id"],
        revision_assessments=[{"prior_concern_id": "C1", "disposition": "withdrawn", "rationale": "The author says it is fixed"}])
    assert denied["status"] == "error" and "references" in denied["error"]
    accepted = _call(reviewer, "record_revision_assessments", artifact_under_review=subject["id"],
        revision_assessments=[{"prior_concern_id": "C1", "disposition": "withdrawn",
            "rationale": "The original source explicitly defines four items; the earlier missing-denominator criticism was not justified.",
            "references": [{"path": str(source), "location": "line 1"}]}])
    assert accepted["status"] == "success", accepted
    _, record, native = _finish(reviewer, subject)
    assert not record["metadata"].get("review_incomplete")
    assert not native["revision_review"]["missing_required"]
    assert native["revision_review"]["assessments"][0]["disposition"] == "withdrawn"
    assert not native["concerns"]
    assert not validate_review_references(author, native)
    source.write_text("Changed source population\n")
    assert validate_review_references(author, native)


@pytest.mark.parametrize("changed", ["author_response", "prior_snapshot", "prior_native"])
def test_finalized_dialogue_is_revalidated_by_submit_and_completion(tmp_path, monkeypatch, changed):
    from nodes.writing.tests.test_author_delivery import _completion, _native_reviewer
    from nodes.writing.tools import w_deliver, w_referee
    from nodes.writing.tools.w_common import read_json

    author = _bound_author(tmp_path)
    prior_id, _, _ = _prior(author, scope=_scope(author))
    response = paper_dir(author) / "review_response.md"
    response.write_text("C1: a rebuttal supplied for independent assessment, not an author approval.\n")
    _native_reviewer(author, monkeypatch)
    reviewed = asyncio.run(w_referee._referee_review(author, previous_critique_id=prior_id,
                                                    response_path=str(response)))
    assert reviewed["status"] == "success" and not reviewed["review_observations"], reviewed
    report = read_json(paper_dir(author) / "referee_report.json")
    subject = author.read_artifact(report["subject_artifact_id"])
    context = subject["metadata"]["revision_context"]
    # The author may prepare a new response without rewriting this round's copy.
    response.write_text("A later ordinary editable response for the next round.\n")
    submitted = asyncio.run(w_deliver._submit_manuscript(author))
    assert submitted["status"] == "success", submitted
    assert not _completion(author)["observations"]

    frozen = ({"author_response": Path(context["author_response"]["snapshot_path"]),
               "prior_snapshot": Path(context["prior_critique_snapshot"]["path"]),
               "prior_native": author.find_artifact_path(prior_id)})[changed]
    frozen.write_bytes(frozen.read_bytes() + b"\nChanged after native review finalized.\n")
    resubmit = asyncio.run(w_deliver._submit_manuscript(author))
    assert resubmit["status"] == "success", resubmit
    assert any("frozen revision dialogue" in gap for gap in resubmit["known_gaps"])
    assert "native_review" not in author.read_artifact(resubmit["artifact"]["id"])["metadata"]
    decision = _completion(author)
    assert any("frozen revision dialogue" in error for error in decision["review_binding_errors"])


def test_finalized_unverified_inherited_report_snapshot_is_revalidated(tmp_path):
    author = _bound_author(tmp_path)
    context = prepare_revision_context(author, scope=_scope(author),
        snapshot_dir=paper_dir(author) / "review_snapshots" / "legacy-final-validation",
        inherited_report={"critique_artifact_id": "missing_native_critique", "comments": ["Legacy navigation only"]})
    subject = _subject(author, "legacy_final_validation", context=context)
    _, _, native = _finish(_reviewer(author), subject)
    assert not validate_review_references(author, native)
    frozen = Path(context["unverified_inherited_report_snapshot"]["path"])
    frozen.write_bytes(frozen.read_bytes() + b"\nChanged legacy navigation after review.\n")
    assert any("frozen revision dialogue" in error for error in validate_review_references(author, native))


@pytest.mark.parametrize("disposition", ["maintained", "unverified"])
def test_unresolved_major_remains_active_even_with_a_favourable_new_verdict(tmp_path, disposition):
    author = _bound_author(tmp_path)
    critique_id, _, _ = _prior(author)
    subject = _subject(author, "unresolved_revision", context=_context(author, critique_id))
    reviewer = _reviewer(author)
    result = _call(reviewer, "record_revision_assessments", artifact_under_review=subject["id"],
        revision_assessments=[{"prior_concern_id": "C1", "disposition": disposition,
                              "rationale": "This consequential comparison remains unsupported in the current evidence."}])
    assert result["status"] == "success", result
    _, _, native = _finish(reviewer, subject)
    assert native["concerns"][0]["severity"] == "major"
    assert native["concerns"][0]["revision_disposition"] == disposition
    assert native["revision_review"]["missing_required"] == []


def test_latest_same_session_review_is_required_but_other_sessions_do_not_leak_into_fresh_tasks(tmp_path):
    author = _bound_author(tmp_path)
    scope = _scope(author)
    first, _, _ = _prior(author, name="first_review", scope=scope)
    second, _, _ = _prior(author, name="second_review", scope=scope)
    with pytest.raises(ValueError, match="latest"):
        _context(author, first, scope=scope)
    assert _context(author, second, scope=scope)["prior_critique"]["artifact_id"] == second
    fresh_scope = {**scope, "session_id": "different-fresh-session"}
    assert prepare_revision_context(author, scope=fresh_scope,
        snapshot_dir=paper_dir(author) / "review_snapshots" / "fresh") is None
    author.find_artifact_path(second).write_text("Damaged latest native credential")
    with pytest.raises(ValueError, match="changed"):
        prepare_revision_context(author, scope=scope,
            snapshot_dir=paper_dir(author) / "review_snapshots" / "damaged")


def test_unverifiable_imported_report_is_navigation_but_an_explicit_fake_credential_is_rejected(tmp_path):
    author = _bound_author(tmp_path)
    inherited = {"critique_artifact_id": "review_critique__former_platform_missing",
                 "verdict": "approve", "comments": ["Legacy ordinary file, not a native credential"]}
    context = prepare_revision_context(author, scope=_scope(author),
        snapshot_dir=paper_dir(author) / "review_snapshots" / "legacy-import", inherited_report=inherited)
    assert context["selection"] == "unverified_inherited_report"
    assert context["prior_critique"] is None and not context["required_concern_ids"]
    assert context["unverified_previous_review"]["claimed_critique_id"] == inherited["critique_artifact_id"]
    with pytest.raises(ValueError, match="Missing"):
        prepare_revision_context(author, scope=_scope(author),
            snapshot_dir=paper_dir(author) / "review_snapshots" / "explicit-fake",
            previous_critique_id=inherited["critique_artifact_id"], inherited_report=inherited)


def test_review_can_reference_authorised_shared_papers_without_granting_response_or_arbitrary_file_access(tmp_path):
    from core.paths import literature_papers_dir
    author = _bound_author(tmp_path)
    paper = literature_papers_dir() / "reference.pdf"
    paper.parent.mkdir(parents=True, exist_ok=True)
    paper.write_bytes(b"A shared archived paper fixture")
    references = capture_references(author, [{"path": str(paper), "location": "page 2"}])
    assert references[0]["sha256"] == hashlib.sha256(paper.read_bytes()).hexdigest()
    outside = tmp_path / "not-authorised.txt"
    outside.write_text("Unrelated external content")
    with pytest.raises(ValueError):
        capture_references(author, [{"path": str(outside)}])
    critique_id, _, _ = _prior(author)
    with pytest.raises(ValueError, match="responses stay"):
        _context(author, critique_id, response_path=str(paper))


def test_figure_navigation_uses_the_real_native_entry_dependencies_not_canonical_section_names(tmp_path):
    from nodes.writing.tests.test_native_project import _state, _source_zip
    from nodes.writing.tools import w_project, w_referee
    state = _state(tmp_path)
    archive = _source_zip(state, {
        "tex/article.tex": r"\documentclass{article}\begin{document}\input{parts/findings}\end{document}",
        "parts/findings.tex": r"\begin{figure}\includegraphics{assets/result}\caption{The selected figure}\end{figure}",
        "unused/old.tex": r"\begin{figure}\includegraphics{old}\caption{An uncompiled old figure}\end{figure}",
        "assets/result.pdf": "% fixture figure bytes"})
    configured = asyncio.run(w_project._configure_manuscript_project(state, source_path=str(archive)))
    assert configured["status"] == "success", configured
    root = manuscript_dir(state)
    render = {"source_manifest": {"files": [{"path": str(root / name)}
              for name in ["tex/article.tex", "parts/findings.tex", "assets/result.pdf"]]}}
    navigation = w_referee._figure_crosswalk(state, render=render)
    assert "The selected figure" in navigation and "parts/findings.tex" in navigation
    assert "An uncompiled old figure" not in navigation


def test_final_claim_batches_are_atomic_and_missing_targets_make_the_native_review_incomplete(tmp_path):
    author = _bound_author(tmp_path)
    targets = [{"id": "summary-1", "target_id": "summary-1", "text": "Three of four items",
                "sha256": "fixture-target-sha", "location": {"path": "abstract.tex", "start_line": 1}}]
    subject = _subject(author, "final_targets", targets=targets)
    reviewer = _reviewer(author)
    invalid = _call(reviewer, "record_claim_checks", artifact_under_review=subject["id"], claim_checks=[
        {"target_id": "summary-1", "status": "unverified", "rationale": "No supplied source allows checking the count"},
        {"target_id": "not-a-current-target", "status": "unverified", "rationale": "Wrong target"}])
    assert invalid["status"] == "error"
    assert not reviewer.hook_state["_critique_draft"].get("final_claim_checks")
    _, record, native = _finish(reviewer, subject)
    assert record["metadata"]["review_incomplete"]
    assert native["final_claim_coverage"]["unchecked"] == ["summary-1"]
    reviewer = _reviewer(author)
    checked = _call(reviewer, "record_claim_checks", artifact_under_review=subject["id"], claim_checks=[
        {"target_id": "summary-1", "status": "unverified", "rationale": "Count cannot be established from the supplied evidence; it is unknown, not disproved."}])
    assert checked["status"] == "success", checked
    _, record, native = _finish(reviewer, subject, "scoped_unverified")
    assert not record["metadata"].get("review_incomplete")
    assert native["final_claim_coverage"]["unchecked"] == []
    assert native["final_claim_coverage"]["unverified"] == ["summary-1"]
    assert not native["concerns"], "Unknown checks do not automatically become false claims or fabricated major concerns"


def test_scheduler_review_of_export_receives_the_same_prior_concerns(tmp_path):
    from core.review_revision import subject_context
    from nodes.writing.tools.w_deliver import _submit_manuscript

    author = _bound_author(tmp_path)
    prior_id, prior, _ = _prior(author, scope=_scope(author))
    delivery = asyncio.run(_submit_manuscript(author, source_only=True))
    assert delivery["status"] == "success", delivery
    reviewer = _reviewer(author)
    subject, context = subject_context(reviewer, delivery["artifact"]["id"])
    assert subject["metadata"]["manuscript_scope"] == _scope(author)
    assert context["prior_critique"]["artifact_id"] == prior_id
    assert context["prior_critique"]["content_hash"] == prior["content_hash"]
    assert context["required_concern_ids"] == ["C1"]

def test_scientific_handback_identity_survives_working_edits_and_rejects_unbound_issues(tmp_path):
    from nodes.writing.work_owner import scientific_handback
    author = _bound_author(tmp_path)
    critique, record, opinion = _prior(author, scope=_scope(author))
    action = {"critique_id": critique, "version": record["version"], "concern_ids": ["C1"]}
    first = scientific_handback(author, {"revision_action": action})
    assert first
    target = manuscript_dir(author) / "sections/results.tex"
    target.write_text(target.read_text() + "Local copy edit.")
    assert scientific_handback(author, {"revision_action": action}) == first
    assert not scientific_handback(author, {"revision_action": {**action, "concern_ids": ["absent"]}})

@pytest.mark.parametrize("previous_stage", ["layout_revision", "final_observation", "export"])
def test_new_bound_science_assignment_resumes_original_author_before_old_closeout(tmp_path, monkeypatch, previous_stage):
    from core.loader import load_harness
    from nodes.writing import agent_loop, work_owner
    author = _bound_author(tmp_path)
    from core.research_intake import record_intake
    author.session_id = "scientific-handback"
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Revise the entire scientific manuscript", session_id=author.session_id)
    critique, record, _ = _prior(author, scope=_scope(author))
    original = {"writing_work": {"scope": "complete_manuscript", "requested_outputs": ["source", "pdf"]}}
    owner = work_owner.accept_owner(author, original)
    harness = load_harness("writing")
    state = agent_loop._load(author, owner, harness)
    state.update(stage=previous_stage, used_turns=12)
    agent_loop._save(author, state)
    delta = {"revision_action": {"critique_id": critique, "version": record["version"], "concern_ids": ["C1"]}}
    author.hook_state["node_inputs"] = work_owner.continuation_inputs(author, delta)
    class EnteredPhase(Exception):
        pass
    async def observe(harness, state, messages, llm, work):
        assert state is author and work["stage"] == "author_followup"
        assert work["followup_index"] == 1 and work["used_turns"] == 12
        assert work["accepted_scientific_handback"] == work_owner.scientific_handback(author, delta)
        raise EnteredPhase()
    monkeypatch.setattr(agent_loop, "_segment", observe)
    with pytest.raises(EnteredPhase):
        asyncio.run(agent_loop.run_loop(harness, author, [], None))


def test_history_references_do_not_invalidate_a_later_signed_finding():
    from core.review_revision import _current_concerns, carry_unassessed_concerns

    prior = {"concern_id": "C2", "concern_hash": "old", "severity": "major", "description": "Prior observation",
             "unassessed_in_current_review": True, "references": [{"path": "methods.tex", "sha256": "archived"}]}
    context = {"schema_version": 2, "prior_critique": {"version": 1, "content_hash": "abc"},
               "prior_concerns": [prior], "required_concern_ids": ["C2"]}
    current_ref = {"path": "measurements.txt", "sha256": "now"}
    assessment = {"prior_concern_id": "C2", "prior_concern_hash": "old", "disposition": "maintained",
                  "rationale": "Our current measurement also contradicts the new text", "references": [current_ref]}
    historical, = carry_unassessed_concerns(context, [], [])
    assert not _current_concerns(context, {"concerns": [historical]}, [])
    maintained, = carry_unassessed_concerns(context, [], [assessment])
    legacy = {**maintained, "concern_id": "C7", "description": assessment["rationale"], "unassessed_in_current_review": True}
    assert not _current_concerns(context, {"concerns": [legacy]}, [assessment])
    new = {**legacy, "references": [current_ref], "unassessed_in_current_review": False}
    changed = {**historical, "description": "Different scientific assertion"}
    wrong_origin = {**historical, "revision_origin": {**historical["revision_origin"], "prior_concern_hash": "different"}}
    for row in [new, changed, wrong_origin]:
        assert _current_concerns(context, {"concerns": [row]}, [assessment]) == [row]
