"""Actual human scope/owner provenance, independent of manuscript genre or claims."""
import json

import pytest

from core.research_intake import record_intake
from core.state import State
from nodes.writing import work_owner


def author(tmp_path, *, session="current"):
    state = State.new("writing", tmp_path / "runs", project_id="work-owner-test", session_id=session)
    state.project_root.mkdir(parents=True, exist_ok=True)
    return state


def test_complete_owner_preserves_original_request_when_parent_sends_polish_delta(tmp_path):
    state = author(tmp_path)
    record_intake(state.project_root, "Rewrite the full research paper and check its scientific argument.", session_id="current")
    original = {"research_question": "Original full scientific task", "writing_work": {"scope": "complete_manuscript"}}
    accepted = work_owner.accept_owner(state, original)
    state.hook_state["node_inputs"] = {"research_question": "Polish only; science is settled", "writing_work": {"scope": "focused_edit"}}
    restored = work_owner.continuation_inputs(state, state.hook_state["node_inputs"])
    assert restored["research_question"] == original["research_question"]
    assert restored["writing_work"] == original["writing_work"]
    assert restored["writing_revision_delta"]["research_question"] == "Polish only; science is settled"
    assert work_owner.accept_owner(state) == accepted
    assert work_owner.effective_scope(state) == "complete_manuscript"
    assert work_owner.continuation_handle(state)["run_id"] == state.run_id
    assert work_owner.continuation_inputs(state, restored) == restored


@pytest.mark.parametrize("scope", [None, "focused_edit", "read_only", {"legacy": "full"}])
def test_local_legacy_and_unknown_requests_never_acquire_full_work_from_genre(tmp_path, scope):
    state = author(tmp_path)
    record_intake(state.project_root, "Check only the old-format field transport. Do not expand the work.", session_id="current")
    inputs = {"research_question": "Nature manuscript", "genre": "full_scientific_article"}
    if scope is not None:
        inputs["writing_work"] = {"scope": scope}
    work_owner.accept_owner(state, inputs)
    assert work_owner.effective_scope(state) in {"unknown", "focused_edit", "read_only"}


@pytest.mark.parametrize("source,session", [("user", "other"), ("parent_note", "current")])
def test_foreign_session_or_parent_note_does_not_become_current_human_authority(tmp_path, source, session):
    state = author(tmp_path)
    record_intake(state.project_root, "Full manuscript task from a different authority", source=source, session_id=session)
    accepted = work_owner.accept_owner(state, {"writing_work": {"scope": "complete_manuscript"}})
    assert accepted["accepted"]["human_requests"] == []
    assert work_owner.effective_scope(state) == "unknown"


def test_actual_host_human_decision_note_remains_a_human_amendment(tmp_path):
    state = author(tmp_path)
    record_intake(state.project_root, "Prior task in another session", session_id="other")
    record_intake(state.project_root, "Human decision: rewrite the complete paper", source="decision_note", session_id="current")
    accepted = work_owner.accept_owner(state, {"writing_work": {"scope": "complete_manuscript"}})
    assert work_owner.effective_scope(state) == "complete_manuscript"
    assert accepted["accepted"]["human_requests"][0]["source"] == "decision_note"


def test_input_projection_is_identified_separately_from_original_bytes(tmp_path, monkeypatch):
    state = author(tmp_path)
    record_intake(state.project_root, "Full rewrite", session_id="current")
    original = {"research_question": "Sensitive example value", "writing_work": {"scope": "complete_manuscript"}}
    real_redact = work_owner.redact

    def safe(value):
        # Exercise the same recursive safety projection boundary with a
        # controlled token, without installing a real secret in the environment.
        return json.loads(json.dumps(real_redact(value)).replace("Sensitive example value", "REDACTED"))

    monkeypatch.setattr(work_owner, "redact", safe)
    accepted = work_owner.accept_owner(state, original)["accepted"]
    assert accepted["node_inputs_sha256"] != accepted["stored_inputs_projection_sha256"]
    assert "writing_revision_delta" not in work_owner.continuation_inputs(state, original)
    assert "writing_revision_delta" not in work_owner.continuation_inputs(state, accepted["original_node_inputs"])


@pytest.mark.parametrize("actually_received", [False, True])
def test_only_a_request_actually_received_by_this_session_anchors_its_scope(tmp_path, actually_received):
    state = author(tmp_path)
    record_intake(state.project_root, "Same full rewrite request", session_id="other")
    if actually_received:
        record_intake(state.project_root, "Same full rewrite request", session_id="current")
    owner = work_owner.accept_owner(state, {"writing_work": {"scope": "complete_manuscript"}})
    assert work_owner.effective_scope(state) == ("complete_manuscript" if actually_received else "unknown")
    assert [row["session_id"] for row in owner["accepted"]["human_requests"]] == (["current"] if actually_received else [])


def test_new_real_human_amendment_can_narrow_scope_without_marking_old_work_done(tmp_path):
    state = author(tmp_path)
    record_intake(state.project_root, "Full scientific rewrite", session_id="current")
    original = work_owner.accept_owner(state, {"writing_work": {"scope": "complete_manuscript"}})
    with pytest.raises(ValueError):
        work_owner.amend_scope(state, scope="focused_edit", human_amendment_index=0)
    record_intake(state.project_root, "Stop the full revision; only fix the requested figure caption now.", session_id="current")
    revised = work_owner.amend_scope(state, scope="focused_edit", human_amendment_index=0)
    assert revised["accepted_digest"] == original["accepted_digest"]
    assert revised["accepted"] == original["accepted"]
    assert work_owner.effective_scope(state) == "focused_edit"
    assert "not marked done" in revised["scope_revisions"][0]["unfinished_work"]
    with pytest.raises(ValueError):
        work_owner.amend_scope(state, scope="complete_manuscript", human_amendment_index=0)


def test_actual_read_only_promise_cannot_be_overridden_by_complete_plan(tmp_path):
    state = author(tmp_path)
    record_intake(state.project_root, "Only read and report", session_id="current")
    from core.side_effect_contract import declare_read_only
    declare_read_only(state)
    work_owner.accept_owner(state, {"writing_work": {"scope": "complete_manuscript"}})
    assert work_owner.effective_scope(state) == "read_only"
    record_intake(state.project_root, "Another current message", session_id="current")
    with pytest.raises(ValueError):
        work_owner.amend_scope(state, scope="complete_manuscript", human_amendment_index=0)


def test_owner_identity_and_saved_intent_cannot_be_silently_replaced(tmp_path):
    state = author(tmp_path)
    record_intake(state.project_root, "Full rewrite", session_id="current")
    work_owner.accept_owner(state, {"writing_work": {"scope": "complete_manuscript"}})
    path = state.root / "writing_owner.json"
    saved = path.read_text()
    changed = json.loads(saved)
    changed["accepted"]["scope"] = "focused_edit"
    path.write_text(json.dumps(changed))
    with pytest.raises(ValueError):
        work_owner.accept_owner(state)
    path.write_text(saved)
    state.session_id = "another-session"
    with pytest.raises(ValueError):
        work_owner.load_owner(state)


def test_legacy_protected_sources_allow_the_requested_derived_paper(tmp_path):
    from core.side_effect_contract import declare_read_only, promised_read_only, refuse_user_source_write
    from core.project_workspace import ProjectWorkspaceError
    state = author(tmp_path)
    record_intake(state.project_root, "Keep the originals untouched. Deliver a revised paper and PDF.",
                  session_id="current")
    declare_read_only(state, quote="Keep the originals untouched")
    plan = {"scope": "complete_manuscript", "requested_outputs": ["source", "pdf"]}
    owner = work_owner.accept_owner(state, {"writing_work": plan})
    assert owner["accepted"]["scope"] == "complete_manuscript"
    # This is the exact older owner shape from the production interruption.
    owner["accepted"]["scope"] = "read_only"
    owner["accepted_digest"] = work_owner._digest(owner["accepted"])
    path = state.root / "writing_owner.json"
    path.write_text(json.dumps(owner))
    before = path.read_bytes()
    assert work_owner.effective_scope(state) == "complete_manuscript"
    assert path.read_bytes() == before
    promise = promised_read_only(state)
    refuse_user_source_write(promise, "paper/manuscript/main.tex")
    with pytest.raises(ProjectWorkspaceError):
        refuse_user_source_write(promise, "sources/original.tex")


@pytest.mark.parametrize("scope", ["read_only", "focused_edit", "standalone_document"])
def test_pdf_format_does_not_promote_other_task_scopes(tmp_path, scope):
    state = author(tmp_path)
    record_intake(state.project_root, "Work only on the assigned document", session_id="current")
    work_owner.accept_owner(state, {"writing_work": {"scope": scope, "requested_outputs": ["pdf"]}})
    assert work_owner.effective_scope(state) == scope


def test_author_accepts_paper_once_and_brief_keeps_its_own_assignment(tmp_path):
    paper = author(tmp_path)
    record_intake(paper.project_root, "Prepare a full paper on this comparison.", session_id="current")
    original = work_owner.accept_owner(paper, {"task": "Write from the deposited evidence."})
    revised = work_owner.begin_manuscript(paper)
    assert revised["accepted_digest"] == original["accepted_digest"]
    assert work_owner.begin_manuscript(paper) == revised
    assert work_owner.effective_scope(paper) == "complete_manuscript"
    brief = author(tmp_path)
    record_intake(brief.project_root, "For now just summarize the uncertainty.", session_id="current")
    brief.hook_state["deliverable_target"] = {"kind": "research_paper"}
    inputs = work_owner.direct_session_assignment(brief, {"task": "A paragraph for the reader."})
    work_owner.accept_owner(brief, inputs)
    assert work_owner.effective_scope(brief) == "unknown"
    assert work_owner.effective_scope(paper) == "complete_manuscript"
    assert work_owner.load_owner(paper)["accepted"]["human_requests"][-1]["text"].startswith("Prepare a full paper")


def test_author_uses_current_delivery_requirements_without_rewriting_original_scope(tmp_path):
    state = author(tmp_path)
    record_intake(state.project_root, "Continue work on this article.", session_id="current")
    plan = {"scope": "complete_manuscript", "requested_outputs": ["source"]}
    owner = work_owner.accept_owner(state, {"writing_work": plan})
    current = dict(plan, requested_outputs=["pdf", "source"], final_review_scope="full")
    state.hook_state["node_inputs"] = work_owner.continuation_inputs(state, {"writing_work": current})
    assert work_owner.delivery_plan(state, owner) == current
    assert work_owner.load_owner(state)["accepted"]["original_node_inputs"]["writing_work"] == plan
    state.hook_state["node_inputs"] = work_owner.continuation_inputs(state, {
        "writing_work": dict(current, scope="standalone_document")})
    assert work_owner.delivery_plan(state, owner) == plan
