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
@pytest.mark.parametrize("legacy_intent", [False, True])
def test_runtime_source_review_reuses_exact_subject_after_snapshot_commit_gap(
        tmp_path, monkeypatch, lose_snapshot_result, legacy_intent):
    author = _bound_author(tmp_path)
    author.session_id = "same-writing-owner"
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Rewrite the full scientific paper", session_id=author.session_id)
    owner = work_owner.accept_owner(author, {"research_question": "Full scientific paper", "writing_work": {"scope": "complete_manuscript"}})
    fragment = manuscript_dir(author) / "sections/results.tex"
    fragment.write_text(fragment.read_text() +
                        "\n\\section{Results}SOURCE_ONLY_FINAL_FRAGMENT\n"
                        "\\section{Conclusion}The estimate applies to this sample.\n")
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
    from core import runtime_phase
    dispatch_child = runtime_phase.dispatch_child

    async def dispatch_legacy(state, **kwargs):
        kwargs["node_inputs"] = {key: value for key, value in kwargs["node_inputs"].items()
                                 if key != "subject_version"}
        return await dispatch_child(state, **kwargs)

    with monkeypatch.context() as first_dispatch:
        if legacy_intent:
            first_dispatch.setattr(runtime_phase, "dispatch_child", dispatch_legacy)
        first = asyncio.run(w_referee._runtime_referee_review(author,
            owner_digest=owner["accepted_digest"], phase_key="initial_scientific_read"))
    saved = runtime_phase.load(author)["phases"]["initial_scientific_read"]["intent"]
    assert ("subject_version" in saved["node_inputs"]) is not legacy_intent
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
    # Use this real native opinion, then change the frozen scientific source:
    # this is a different subject, not a borrowed approval or a second full read.
    fragment.write_text(fragment.read_text() + "\nA further limit applies to this estimate.\n")
    check = author.project_worktree / "sources" / "independent_check.txt"
    check.write_text("Newly consulted cross-check of the revised limit.")
    author.files_read.add(str(check))
    async def observe_final(state, active):
        return state.read_artifact(active["subject_artifact_id"])["metadata"]
    monkeypatch.setattr(w_referee, "_dispatch_review_attempt", observe_final)
    final = asyncio.run(w_referee._runtime_referee_review(author, owner_digest=owner["accepted_digest"],
        phase_key="final_argument:0:read:0", prior_full_opinion=first["full_scope_opinion_received"]))
    assert final["review_request"]["kind"] == "focused"
    first_hint = author.read_artifact(first["subject_artifact_id"])["metadata"]["runtime_rubric_hint"]
    assert "首稿" in first_hint and "首稿" not in final["runtime_rubric_hint"]
    delta = final["review_request"]["revision_delta"]
    assert delta["previous_subject"]["artifact_id"] == first["subject_artifact_id"]
    assert any(row["path"].endswith("results.tex") for row in delta["compilation_inputs"])
    same_file = [row for row in final["final_claim_targets"]
                 if row["location"]["path"].endswith("results.tex")]
    unchanged = next(row for row in same_file if "SOURCE_ONLY_FINAL_FRAGMENT" in row["text"])
    changed = next(row for row in same_file if "A further limit" in row["text"])
    assert changed["target_id"] in delta["affected_target_ids"]
    assert unchanged["target_id"] not in delta["affected_target_ids"]
    assert any(r["path"].endswith(check.name) and r["change"] == "newly_observed"
               for r in delta["observed_evidence"])
    assert unchanged["target_id"] not in final["review_request"]["requested_target_ids"]
    assert unchanged["target_id"] in final["review_request"]["all_current_target_ids"]


@pytest.mark.parametrize(("phase", "prior_full", "explicit_full"), [
    ("initial_scientific_read", False, False),
    ("final_argument:0:read:0", False, False),
    ("final_argument:0:read:0", True, True),
])
def test_full_read_freezes_current_pdf_and_its_inputs(tmp_path, monkeypatch, phase, prior_full, explicit_full):
    from pathlib import Path
    from nodes.writing.tests.test_author_delivery import _rendered

    author = _bound_author(tmp_path)
    author.session_id = "current-render-owner"
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Revise this paper", session_id=author.session_id)
    plan = {"scope": "complete_manuscript"}
    if explicit_full:
        plan["final_review_scope"] = "full"
    owner = work_owner.accept_owner(author, {"research_question": "Full paper", "writing_work": plan})
    render = _rendered(author)

    async def observe_subject(state, active):
        return state.read_artifact(active["subject_artifact_id"])["metadata"]

    monkeypatch.setattr(w_referee, "_dispatch_review_attempt", observe_subject)
    review = asyncio.run(w_referee._runtime_referee_review(author, owner_digest=owner["accepted_digest"],
                                                           phase_key=phase, prior_full_opinion=prior_full))
    assert review["review_request"]["requested_scope"] == "full"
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
