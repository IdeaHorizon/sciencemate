"""Lifecycle and dependency regressions; not scientific or paper quality evidence."""
import hashlib
import json
from pathlib import Path

import pytest

from core.research_workspace import bind_owner, read_workspace, remember
from core.state import State


def state(tmp_path, run_id="owner"):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return State(run_id=run_id, node_type="research", root=tmp_path / "runs" / run_id,
                 project_id="study", project_worktree=project)


def test_evidence_changes_invalidate_transitive_reasoning_and_manuscript_locations(tmp_path):
    owner = state(tmp_path)
    (owner.project_worktree / "data.txt").write_text("4")
    remember(owner, key="measurement", kind="claim", text="Observed 4", evidence_paths=["data.txt"])
    remember(owner, key="interpretation", kind="decision", text="Conditional interpretation",
             depends_on=["measurement"])
    remember(owner, key="abstract", kind="claim", text="Actual manuscript implication",
             depends_on=["interpretation"], manuscript_paths=["paper/abstract.tex"])
    (owner.project_worktree / "data.txt").write_text("5")
    work = read_workspace(owner)
    assert all(row["needs_reassessment"] for row in work["records"].values())
    remember(owner, key="measurement", kind="claim", text="Observed 5", evidence_paths=["data.txt"])
    assert not read_workspace(owner)["records"]["measurement"]["needs_reassessment"]
    assert read_workspace(owner)["records"]["abstract"]["needs_reassessment"]
    remember(owner, key="interpretation", kind="decision", text="Reassessed actual 5",
             depends_on=["measurement"])
    assert read_workspace(owner)["records"]["abstract"]["needs_reassessment"]


def test_judgment_changes_require_reassessment_even_when_data_unchanged(tmp_path):
    owner = state(tmp_path)
    remember(owner, key="method", kind="decision", text="Initial interpretation")
    remember(owner, key="result", kind="claim", text="Dependent result", depends_on=["method"])
    remember(owner, key="method", kind="decision", text="Refuted after an identity control")
    work = read_workspace(owner)
    assert work["records"]["result"]["needs_reassessment"]
    assert work["events"][-1]["previous"]["text"] == "Initial interpretation"
    assert not work["records"]["method"]["scientific_approval_implied"]


def test_no_duplicate_owner_and_no_cross_project_workspace(tmp_path):
    owner = state(tmp_path)
    bind_owner(owner)
    bind_owner(owner)
    with pytest.raises(ValueError, match="already has"):
        bind_owner(state(tmp_path, "replacement"))
    owner.session_id = "another-session"
    with pytest.raises(ValueError, match="another project/session"):
        read_workspace(owner)


def test_repeated_receipt_is_idempotent_and_cyclic_dependencies_rejected(tmp_path):
    owner = state(tmp_path)
    args = dict(key="a", kind="issue", text="Unresolved scientific question")
    first = remember(owner, **args)
    second = remember(owner, **args)
    assert first == second and len(read_workspace(owner)["events"]) == 1
    remember(owner, key="b", kind="decision", text="Argument", depends_on=["a"])
    with pytest.raises(ValueError, match="cycle"):
        remember(owner, **args, depends_on=["b"])


def test_evidence_reference_cannot_escape_project_or_invent_files(tmp_path):
    owner = state(tmp_path)
    with pytest.raises(ValueError, match="inside"):
        remember(owner, key="x", kind="claim", text="x", evidence_paths=["../private"])
    with pytest.raises(ValueError, match="does not exist"):
        remember(owner, key="x", kind="claim", text="x", evidence_paths=["missing.csv"])


def test_authenticated_review_preserves_historical_sources_and_answers_on_reimport(tmp_path):
    from core.research_workspace import address_issue, observe_review, plan_research_action
    owner = state(tmp_path)
    data = owner.project_worktree / "acquisition"
    data.write_bytes(b"actual original measurements")
    digest = hashlib.sha256(data.read_bytes()).hexdigest()
    key = "review:critique:version:one"
    ref = {"path": str(data), "location": "channel description on line 7", "sha256": digest}
    native = {"concerns": [{"concern_id": "one", "references": [ref,
        {**ref, "path": str(tmp_path / "external")}, {"artifact_id": "existing"}]}]}
    remember(owner, key=key, kind="issue", text="Previous native report")
    answer = address_issue(owner, issue_key=key, reasoning="Rebutted the proposal", disposition="rebutted")
    observe_review(owner, "critique", "version", native)
    work = read_workspace(owner)
    bound = {**ref, "path": "acquisition"}
    assert work["records"][key]["evidence"] == [bound]
    migrated = work["records"][answer["key"]]
    assert migrated["revision"] == answer["revision"] and not migrated["issue_evidence_at_response"]
    assert migrated["issue_evidence_linked_later"] == [bound]
    assert work["issue_states"][key] == "addressed_opinion"
    observe_review(owner, "critique", "version", native)
    assert read_workspace(owner)["revision"] == work["revision"]
    data.unlink()
    external = tmp_path / "external"
    external.write_bytes(b"private")
    data.symlink_to(external)
    refs = plan_research_action(owner, key="independent-check", text="Check the acquisition", issue_key=key)
    assert refs == [{**bound, "current_sha256": None}]
    assert read_workspace(owner)["issue_states"][key] == "needs_reassessment"
    data.unlink()
    data.write_text("new original")
    reply = address_issue(owner, issue_key=key, reasoning="Interpreted the revised records", disposition="corrected",
                          evidence_paths=["acquisition"])
    assert not reply["needs_reassessment"] and "issue_evidence_linked_later" not in reply
    assert read_workspace(owner)["issue_states"][key] == "addressed_opinion"


def test_published_reasoning_can_travel_to_new_session_without_old_executor_identity(tmp_path):
    import shutil
    owner = state(tmp_path)
    owner.session_id = "first-session"
    bind_owner(owner)
    remember(owner, key="question", kind="question", text="Actual inherited research question")
    copied_project = tmp_path / "published-copy"
    # Only scientific working files travel with a project publication; runtime
    # control is ignored by the normal project repository.
    shutil.copytree(owner.project_worktree / "paper", copied_project / "paper")
    successor = State(run_id="next-owner", node_type="research", root=tmp_path / "next-run",
                      project_id="study", session_id="second-session", project_worktree=copied_project)
    assert read_workspace(successor)["owner"] is None
    assert read_workspace(successor)["records"]["question"]["text"] == "Actual inherited research question"
    bind_owner(successor)
    assert read_workspace(successor)["owner"]["run_id"] == "next-owner"
    assert read_workspace(owner)["owner"]["run_id"] == "owner"


def test_issue_can_be_rebutted_without_new_work_and_reopens_after_evidence_change(tmp_path):
    from core.research_workspace import address_issue
    owner = state(tmp_path)
    evidence = owner.project_worktree / "existing.txt"
    evidence.write_text("actual existing evidence")
    remember(owner, key="criticism", kind="issue", text="A possibly false objection")
    address_issue(owner, issue_key="criticism", reasoning="Existing evidence rebuts the objection",
                  disposition="rebutted", evidence_paths=["existing.txt"])
    assert read_workspace(owner)["issue_states"]["criticism"] == "addressed_opinion"
    assert not any(row["kind"] == "next_action" for row in read_workspace(owner)["records"].values())
    evidence.write_text("changed evidence")
    assert read_workspace(owner)["issue_states"]["criticism"] == "needs_reassessment"


def test_changed_prose_is_observed_without_automatically_reopening_science(tmp_path):
    from core.research_workspace import address_issue
    owner = state(tmp_path)
    source = owner.project_worktree / "result.tex"
    source.write_text("Corrected actual manuscript")
    remember(owner, key="issue", kind="issue", text="Scientific issue")
    address_issue(owner, issue_key="issue", reasoning="Recomputed and updated the paper",
                  disposition="corrected", manuscript_paths=["result.tex"])
    source.write_text("Later modified manuscript")
    work = read_workspace(owner)
    assert work["issue_states"]["issue"] == "addressed_opinion"
    assert work["records"]["response:issue"]["manuscript_changed_since_response"]
    assert not work["records"]["response:issue"]["needs_reassessment"]


def test_reply_to_obsolete_manuscript_tracks_current_scientific_basis(tmp_path):
    from core.research_workspace import address_issue
    owner = state(tmp_path)
    raw = owner.project_worktree / "observations"
    draft = owner.project_worktree / "results.tex"
    raw.write_text("original observations")
    draft.write_text("superseded figure")
    objection = remember(owner, key="units", kind="issue", text="Figure disagrees with measurements",
                          evidence_paths=["results.tex", "observations"])
    draft.write_text("corrected figure")
    args = dict(issue_key="units", reasoning="Recomputed conversion and revised figure",
                disposition="corrected", evidence_paths=["observations"], manuscript_paths=["results.tex"])
    reply = address_issue(owner, **args)
    work = read_workspace(owner)
    assert work["records"]["units"]["evidence"] == objection["evidence"]
    assert work["records"]["units"]["needs_reassessment"]
    assert work["issue_states"]["units"] == "addressed_opinion"
    from nodes.research.hooks import _pending_reassessment
    assert _pending_reassessment(work) == []
    assert not reply["scientific_approval_implied"]
    assert reply["issue_evidence_at_response"] == reply["evidence"]
    remember(owner, key="unrelated", kind="question", text="Independent question")
    before = read_workspace(owner)
    assert address_issue(owner, **args) == reply
    assert read_workspace(owner) == before
    draft.write_text("editorial clarification")
    work = read_workspace(owner)
    assert work["issue_states"]["units"] == "addressed_opinion"
    assert work["records"][reply["key"]]["manuscript_changed_since_response"]
    raw.write_text("revised observations")
    work = read_workspace(owner)
    assert set(_pending_reassessment(work)) == {"units", reply["key"]}
    assert work["issue_states"]["units"] == "needs_reassessment"
    assert address_issue(owner, **args)["revision"] == reply["revision"] + 1
    assert read_workspace(owner)["issue_states"]["units"] == "addressed_opinion"
    remember(owner, key="units", kind="issue", text="A different objection",
             evidence_paths=["observations"])
    work = read_workspace(owner)
    assert work["records"][reply["key"]]["needs_reassessment"]
    assert work["issue_states"]["units"] == "open"


@pytest.mark.parametrize("replacement", ["deleted", "external_symlink"])
def test_response_can_document_unavailable_historical_source_without_claiming_to_read_it(tmp_path, replacement):
    from core.research_workspace import address_issue
    owner = state(tmp_path)
    raw = owner.project_worktree / "original"
    raw.write_text("initial")
    remember(owner, key="objection", kind="issue", text="Original observation", evidence_paths=["original"])
    raw.unlink()
    if replacement == "external_symlink":
        outside = tmp_path / "private"
        outside.write_text("outside project")
        raw.symlink_to(outside)
    args = dict(issue_key="objection", reasoning="No original available to decide", disposition="unresolved")
    with pytest.raises(ValueError):
        address_issue(owner, **args, evidence_paths=["original"])
    assert read_workspace(owner)["issue_states"]["objection"] == "open"
    reply = address_issue(owner, **args)
    assert not reply["evidence"]
    assert reply["issue_evidence_at_response"] == [{"path": "original", "sha256": None}]
    assert read_workspace(owner)["issue_states"]["objection"] == "unresolved"
    raw.unlink(missing_ok=True)
    raw.write_text("restored original")
    assert read_workspace(owner)["issue_states"]["objection"] == "needs_reassessment"


def test_historical_objection_and_real_scientific_dependencies_have_different_lifetimes(tmp_path):
    from core.research_workspace import address_issue
    owner = state(tmp_path)
    raw = owner.project_worktree / "raw"
    raw.write_text("first measurement")
    remember(owner, key="calculation", kind="claim", text="Calculated value", evidence_paths=["raw"])
    remember(owner, key="issue", kind="issue", text="Check the interpretation", depends_on=["calculation"])
    raw.write_text("new batch")
    args = dict(issue_key="issue", reasoning="Rechecked interpretation", disposition="rebutted")
    assert address_issue(owner, **args)["needs_reassessment"]
    remember(owner, key="calculation", kind="claim", text="Recalculated new batch", evidence_paths=["raw"])
    assert read_workspace(owner)["issue_states"]["issue"] == "needs_reassessment"
    reply = address_issue(owner, **args)
    assert not reply["needs_reassessment"]
    # Pre-change replies retain conservative interpretation until actually answered again.
    path = owner.project_worktree / "paper/research_reasoning/workspace.json"
    journal = json.loads(path.read_text())
    del journal["records"][reply["key"]]["subject_issue"]
    del journal["records"][reply["key"]]["issue_evidence_at_response"]
    path.write_text(json.dumps(journal))
    assert read_workspace(owner)["issue_states"]["issue"] == "needs_reassessment"
    address_issue(owner, **args)
    assert read_workspace(owner)["issue_states"]["issue"] == "addressed_opinion"


@pytest.mark.asyncio
async def test_real_core_research_owner_restores_its_original_human_pause(tmp_path, monkeypatch):
    from core.bootstrap import bootstrap
    from core.executor import finalize_run
    from core.pause import clear_all, get_paused_run
    from core.pause_driver import drive_pause_chain
    from core.llm import LLMResponse
    from nodes.writing.tests.test_project_native_review import _bound_author
    from shared.tools.research import _run_research
    bootstrap()
    fixture = _bound_author(tmp_path)
    parent = State.new("_orchestrator", fixture.root.parent,
                       project_id=fixture.project_id, project_worktree=fixture.project_worktree)
    parent.hook_state["_callable_nodes"] = ["research"]

    class Provider:
        model = "scripted-lifecycle-only"
        count = 0
        async def chat(self, messages, **kwargs):
            self.count += 1
            if self.count == 1:
                return LLMResponse(content="", tool_calls=[{"id": "actual-owner-question",
                    "type": "function", "function": {"name": "request_human_input",
                    "arguments": '{"question":"A lifecycle-only missing choice"}'}}],
                    finish_reason="tool_calls", usage={"total_tokens": 1})
            return LLMResponse(content="Continued original work after the actual reply", tool_calls=[],
                               finish_reason="stop", usage={"total_tokens": 1})
    provider = Provider()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: provider)
    clear_all()
    try:
        first = await _run_research(parent, task="Actual continuing inquiry")
        assert first["status"] == "pause", first
        owner_id = first["child_run_id"]
        clear_all()  # simulate process loss, preserving actual Core checkpoints
        restored = await _run_research(parent, task="Actual continuing inquiry")
        assert restored["status"] == "pause" and restored["child_run_id"] == owner_id
        assert get_paused_run(owner_id)
        async def answer():
            return "Continue the original inquiry"
        await drive_pause_chain(ask_fn=lambda event: answer(), finalize_fn=finalize_run)
        summary = json.loads((parent.root.parent / owner_id / "summary.json").read_text())
        assert summary["status"] == "completed"
        assert read_workspace(parent)["owner"]["run_id"] == owner_id
    finally:
        clear_all()


@pytest.mark.asyncio
async def test_actual_supplement_result_requires_owner_interpretation_before_issue_response(tmp_path, monkeypatch):
    from core.bootstrap import bootstrap
    from core.llm import LLMResponse
    from core.research_workspace import address_issue
    from nodes.writing.tests.test_project_native_review import _bound_author
    from shared.tools.research import _research_work
    bootstrap()
    owner = _bound_author(tmp_path, "research")
    target = owner.project_worktree / "plan" / "recompute.txt"
    draft = owner.project_worktree / "result.tex"
    draft.write_text("Initial manuscript")
    reviewed_digest = hashlib.sha256(draft.read_bytes()).hexdigest()
    remember(owner, key="issue", kind="issue", text="A lifecycle-only numerical question",
             evidence_paths=["result.tex"])
    draft.write_text("Revised before new computation")

    class Provider:
        model = "scripted-lifecycle-only"
        count = 0
        async def chat(self, messages, **kwargs):
            self.count += 1
            if self.count == 1:
                prompt = "\n".join(m.content for m in messages if isinstance(m.content, str))
                assert "result.tex" in prompt and reviewed_digest in prompt
                assert hashlib.sha256(draft.read_bytes()).hexdigest() in prompt
                name = "execute_python"
                arguments = {"code": "from pathlib import Path\np=Path(" + repr(str(target)) + ")\np.parent.mkdir(parents=True,exist_ok=True)\np.write_text(str(2+2))\nprint(p.read_text())"}
            elif self.count == 2:
                actual = next(m for m in reversed(messages)
                              if m.role == "tool" and m.name == "execute_python")
                assert "4" in actual.content
                name = "report_scientific_assessment"
                arguments = {"assessment": "Actual fixture computation returned 4; the caller must interpret it.",
                    "basis": "supplemented_evidence", "evidence_paths": [str(target)]}
            else:
                return LLMResponse(content="Actual lifecycle-only result saved", tool_calls=[],
                                   finish_reason="stop", usage={"total_tokens": 1})
            return LLMResponse(content="", tool_calls=[{"id": "work-" + str(self.count),
                "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}],
                finish_reason="tool_calls", usage={"total_tokens": 1})

    provider = Provider()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: provider)
    result = await _research_work(owner, node_type="analysis", question="Recompute the existing fixture value",
                                  why="Resolve the actual question", issue_key="issue", key="recompute")
    assert result["child_status"] == "completed", result
    assert target.read_text() == "4"
    work = read_workspace(owner)
    assert work["records"]["recompute"]["execution"]["child_run_id"] == result["child_run_id"]
    assert work["records"]["recompute"]["interpretation_pending"]
    assert work["issue_states"]["issue"] == "open"
    address_issue(owner, issue_key="issue", reasoning="Read the actual 4 and rebut the contrary fixture assertion",
                  disposition="rebutted", evidence_paths=["plan/recompute.txt"], work_keys=["recompute"])
    work = read_workspace(owner)
    assert not work["records"]["recompute"]["interpretation_pending"]
    assert not work["records"]["recompute"]["needs_reassessment"]
    assert work["issue_states"]["issue"] == "addressed_opinion"


@pytest.mark.asyncio
async def test_real_core_resume_keeps_one_owner_and_previous_context(tmp_path, monkeypatch):
    from core.bootstrap import bootstrap
    from core.cancellation import current_state
    from core.llm import LLMResponse
    from nodes.writing.tests.test_project_native_review import _bound_author
    from shared.tools.research import _run_research
    bootstrap()
    fixture = _bound_author(tmp_path)
    parent = State.new("_orchestrator", fixture.root.parent,
                       project_id=fixture.project_id, project_worktree=fixture.project_worktree)
    parent.hook_state["_callable_nodes"] = ["research"]
    seen = []

    class Provider:
        model = "scripted-lifecycle-only"
        def __init__(self):
            self.calls = 0
        async def chat(self, messages, **kwargs):
            owner = current_state()
            self.calls += 1
            seen.append((owner.run_id, "\n".join(m.content or "" for m in messages)))
            if self.calls in {1, 3}:
                return LLMResponse(content="", tool_calls=[{"id": "record-" + str(self.calls),
                    "type": "function", "function": {"name": "remember_research", "arguments": json.dumps({
                        "key": "question", "kind": "question", "text": "Original scientific question"})}}],
                    finish_reason="tool_calls", usage={"total_tokens": 1})
            return LLMResponse(content="Lifecycle-only result; no scientific claim or approval.", tool_calls=[],
                               finish_reason="stop", usage={"total_tokens": 1})

    provider = Provider()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: provider)
    first = await _run_research(parent, task="Read the actual project; no manuscript requested")
    second = await _run_research(parent, task="Continue the same inquiry with an additional question")
    assert first["child_run_id"] == second["child_run_id"], (first, second)
    assert len({run_id for run_id, _ in seen}) == 1
    assert "Original scientific question" in seen[-1][1]
    assert "additional question" in seen[-1][1]
