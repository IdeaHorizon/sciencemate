"""Native scientific work-phase identity/recovery, not writing-quality evaluation."""
import asyncio

import pytest

from core.research_intake import record_intake
from core.state import State
from nodes.writing import work_owner
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_source_only_review import SourceReviewer
from nodes.writing.tools import w_referee
from nodes.writing.tools.w_common import manuscript_dir


@pytest.mark.parametrize("lose_snapshot_result", [False, True])
def test_runtime_source_review_reuses_exact_subject_after_snapshot_commit_gap(tmp_path, monkeypatch, lose_snapshot_result):
    author = _bound_author(tmp_path)
    author.session_id = "same-writing-owner"
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Rewrite the full scientific paper", session_id=author.session_id)
    owner = work_owner.accept_owner(author, {"research_question": "Full scientific paper", "writing_work": {"scope": "complete_manuscript"}})
    fragment = manuscript_dir(author) / "sections/results.tex"
    fragment.write_text(fragment.read_text() + "\nSOURCE_ONLY_FINAL_FRAGMENT\n")
    if lose_snapshot_result:
        real_save = author.save_artifact

        def save_then_lose(*args, **kwargs):
            receipt = real_save(*args, **kwargs)
            raise OSError("Typed source subject committed before phase intent")

        monkeypatch.setattr(author, "save_artifact", save_then_lose)
        with pytest.raises(OSError, match="committed before phase"):
            asyncio.run(w_referee._runtime_referee_review(author, owner_digest=owner["accepted_digest"], phase_key="initial_scientific_read"))
        assert not (author.root / "runtime_phases.json").exists()
        author = State.reopen("writing", author.root.parent, author.run_id,
            project_id=author.project_id, session_id=author.session_id, project_worktree=author.project_worktree)
        # The real executor/adapter restores its actual harness capabilities;
        # direct State.reopen alone does not run ordinary loop setup.
        from core.loader import load_harness
        author.hook_state.setdefault("_callable_nodes", list(load_harness("writing").callable_nodes))
    script = SourceReviewer(author)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    first = asyncio.run(w_referee._runtime_referee_review(author,
        owner_digest=owner["accepted_digest"], phase_key="initial_scientific_read"))
    assert first["status"] == "success", (first.get("error"), first.get("child_result"))
    assert first["review_request"]["kind"] == "full" and first["concerns"]
    from nodes.writing.agent_loop import _prior_full_scope_opinion
    recovered_feedback = asyncio.run(_prior_full_scope_opinion(author))
    for field in ("summary", "concerns", "review_request", "review_incomplete"):
        assert recovered_feedback[field] == first[field]
    for _ in range(2):
        recovered = asyncio.run(w_referee._runtime_referee_review(author,
            owner_digest=owner["accepted_digest"], phase_key="initial_scientific_read"))
        assert recovered["subject_artifact_id"] == first["subject_artifact_id"]
        assert recovered["critique_artifact_id"] == first["critique_artifact_id"]
        assert recovered["round"] == first["round"]
    assert script.step == 3  # native one-call opinion is already complete as work
    subjects = [row for row in author.list_artifacts("manuscript", own_only=True)
                if (author.read_artifact(row["id"])["metadata"]).get("runtime_phase")]
    assert len(subjects) == 1


def test_first_scientific_read_freezes_current_pdf_and_its_inputs(tmp_path, monkeypatch):
    from pathlib import Path
    from nodes.writing.tests.test_author_delivery import _rendered

    author = _bound_author(tmp_path)
    author.session_id = "current-render-owner"
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Revise this paper", session_id=author.session_id)
    owner = work_owner.accept_owner(author, {"research_question": "Full paper",
                                     "writing_work": {"scope": "complete_manuscript"}})
    render = _rendered(author)

    async def observe_subject(state, active):
        return state.read_artifact(active["subject_artifact_id"])["metadata"]

    monkeypatch.setattr(w_referee, "_dispatch_review_attempt", observe_subject)
    review = asyncio.run(w_referee._runtime_referee_review(author, owner_digest=owner["accepted_digest"],
                                                           phase_key="initial_scientific_read"))
    assert review["pdf_sha256"] == render["pdf_sha256"]
    assert Path(review["pdf_path"]).read_bytes() == Path(render["pdf_path"]).read_bytes()
    rows = review["render_binding"]["source_manifest"]["files"]
    source = manuscript_dir(author) / "sections/results.tex"
    frozen = Path(review["frozen_inputs_root"]) / next(row["path"] for row in rows if row["path"].endswith("sections/results.tex"))
    original = source.read_bytes()
    source.write_text("A later edit")
    assert frozen.read_bytes() == original


def test_revision_receives_scientific_opinion_once_with_full_record_locations():
    from nodes.writing.agent_loop import _revision_opinion

    concern = {"title": "The comparison uses a different denominator", "severity": "major"}
    conflict = {"status": "contradicted", "target_id": "abstract-denominator",
                "rationale": "The table uses all enrolled cases but the abstract excludes dropouts.",
                "references": [{"path": "original-table.csv", "location": "enrolment counts"}]}
    checks = [{"status": "supported"}, conflict, {"status": "unverified", "target_id": "scope"}]
    review = {"critique_artifact_id": "review_critique__actual", "concerns": [concern],
              "comments": [concern], "final_claim_checks": checks,
              "unverified_checks": ["Missing covariances"], "visual_inspections": [{"pages": [5]}]}
    notice = _revision_opinion(review)
    assert "comments" not in notice and notice["critique_artifact_id"] == review["critique_artifact_id"]
    assert notice["finding_count"] == 3
    fields = {(row["field"], row["index"]): {k: v for k, v in row.items() if k not in {"field", "index"}}
              for row in notice["findings"]}
    assert fields[("concerns", 0)] == concern
    assert [fields[("final_claim_checks", i)] for i in (1, 2)] == checks[1:]
    assert notice["unverified_checks"] == review["unverified_checks"]
    assert _revision_opinion({**review, "comments": ["A distinct finding"]})["comments"] == ["A distinct finding"]
    assert review["final_claim_checks"] is checks


def test_pre_upgrade_full_scope_acknowledgment_resumes_without_another_model_call(tmp_path):
    from core.agent_loop import _persist_messages_checkpoint
    from core.llm import LLMMessage
    from core.loader import load_harness
    from nodes.writing.agent_loop import _segment
    author = _bound_author(tmp_path)
    messages = [
        LLMMessage(role="assistant", content="", tool_calls=[{"id": "review", "type": "function",
            "function": {"name": "referee_review", "arguments": "{}"}}]),
        LLMMessage(role="tool", name="referee_review", tool_call_id="review",
            content='{"status":"success","whole_paper_read":true,"critique_artifact_id":"existing-opinion"}'),
    ]
    work = {"owner_digest": "original-owner", "stage": "delegated_author", "used_turns": 3, "original_cap": 10}
    author.hook_state["_node_work_segment"] = {"request_identity": "original-owner", "stage": "delegated_author:0"}
    _persist_messages_checkpoint(author, messages, turn=3)
    result = asyncio.run(_segment(load_harness("writing"), author, messages, None, work))
    assert result.terminal_cause == "node_work_yield"
    assert result.tool_calls[0]["restored_from_acknowledged_batch"]
    assert result.tool_calls[0]["result"]["critique_artifact_id"] == "existing-opinion"


@pytest.mark.parametrize("stage", ["author_draft", "layout_revision"])
def test_complete_author_render_exports_the_new_pair_before_an_interruption(tmp_path, stage):
    import json
    import zipfile
    from pathlib import Path
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tools import w_render
    from nodes.writing.tools.w_common import paper_dir

    author = _bound_author(tmp_path)
    author.hook_state["_node_work_segment"] = {"stage": stage + ":0"}
    first = _rendered(author)
    asyncio.run(w_render._checkpoint_author_render(author, first))
    receipt = paper_dir(author) / "delivery_report.json"
    old = json.loads(receipt.read_text())
    section = manuscript_dir(author) / "sections/results.tex"
    section.write_text(section.read_text() + "\nCorrected numerical comparison.\n")
    current = _rendered(author)
    asyncio.run(w_render._checkpoint_author_render(author, current))
    new = json.loads(receipt.read_text())
    assert new["source_revision"] != old["source_revision"]
    assert new["source_revision"] == current["source_revision"] and new["pdf_sha256"] == current["pdf_sha256"]
    delivery = current["draft_capture" if stage == "author_draft" else "revision_delivery"]
    with zipfile.ZipFile(Path(delivery["source_bundle_path"])) as project:
        assert project.read("sections/results.tex") == section.read_bytes()
    asyncio.run(w_render._checkpoint_author_render(author, current))
    assert json.loads(receipt.read_text()) == new
