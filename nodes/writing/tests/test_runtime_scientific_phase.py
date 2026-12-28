"""Native scientific work-phase identity/recovery, not writing-quality evaluation."""
import asyncio
import json

import pytest

from core.research_intake import record_intake
from core.state import State
from nodes.writing import work_owner
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_source_only_review import SourceReviewer
from nodes.writing.tools import w_referee
from nodes.writing.tools.w_common import manuscript_dir


@pytest.mark.parametrize("child_status", ["error", "paused", "missing", "wrong_parent"])
def test_changed_revision_recovers_only_its_exact_terminal_review_after_checkpoint_loss(tmp_path, child_status):
    author = _bound_author(tmp_path)
    author.session_id = "original-session"
    call, dispatch = "old-provider-call", "dispatch-old"
    snapshot = author.save_artifact("manuscript", "old_snapshot", "earlier manuscript", metadata={
        "snapshot_for_run_id": author.run_id, "review_tool_call_id": call})
    active = {"round": 1, "subject_artifact_id": snapshot["id"], "tool_call_id": call}
    author.hook_state["writing_active_review"] = active
    author.append_transcript("subagent_call_start", parent_tool_call_id=call, child_node_type="_reviewer",
                             dispatch_id=dispatch)
    child = author.root.parent / "original-reviewer"
    child.mkdir()
    start = {"event": "run_start", "parent_run_id": author.run_id if child_status != "wrong_parent" else "another-author",
             "parent_dispatch_id": dispatch, "session_id": author.session_id, "node_type": "_reviewer"}
    rows = [start]
    if child_status != "missing":
        rows.append({"event": "run_end", "status": child_status})
        (child / "summary.json").write_text(json.dumps({"run_id": child.name, "status": child_status}))
    (child / "transcript.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert w_referee._settle_previous_review(author, active) == (child_status == "error")
    assert ("writing_active_review" in author.hook_state) == (child_status != "error")
    assert author.read_artifact(snapshot["id"])["content"] == "earlier manuscript"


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


def test_timed_formative_read_cannot_stand_in_for_the_final_full_review(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from nodes.writing.agent_loop import _prior_full_scope_opinion

    author = _bound_author(tmp_path)
    author.session_id = "timed-manuscript"
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Write and independently review the paper.", session_id=author.session_id)
    clock = datetime.now(timezone.utc)
    author.research_deadline = {"accepted_at": clock.isoformat(),
        "closeout_at": (clock + timedelta(minutes=29)).isoformat(),
        "deadline_at": (clock + timedelta(minutes=30)).isoformat()}
    owner = work_owner.accept_owner(author, {"research_question": "Write the paper.",
                                    "writing_work": {"scope": "complete_manuscript"}})
    source = manuscript_dir(author) / "sections/results.tex"
    source.write_text(source.read_text() + "\nSOURCE_ONLY_FINAL_FRAGMENT\n")
    def run(phase):
        reviewer = SourceReviewer(author)
        monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: reviewer)
        return asyncio.run(w_referee._runtime_referee_review(author, owner_digest=owner["accepted_digest"],
                                                              phase_key=phase))
    first = run("initial_scientific_read")
    assert first["status"] == "success" and first["review_request"]["kind"] == "focused"
    assert first["concerns"] and not first["full_scope_opinion_received"]
    assert not asyncio.run(_prior_full_scope_opinion(author))
    final = run("final_argument:0:read:0")
    assert final["status"] == "success" and final["review_request"]["kind"] == "full"
    assert final["full_scope_opinion_received"] and final["subject_artifact_id"] != first["subject_artifact_id"]
    from core.runtime_phase import load
    intent = load(author)["phases"]["final_argument:0:read:0"]["intent"]
    assert intent["node_inputs"]["independent_read"] is True
    assert intent["forward_artifact_ids"] == [final["subject_artifact_id"]]
    recovered = run("final_argument:0:read:0")
    assert recovered["critique_artifact_id"] == final["critique_artifact_id"]



def test_final_review_after_lost_provider_collection_uses_changed_manuscript(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    author.session_id = "author-resuming-after-transport-error"
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Revise this paper", session_id=author.session_id)
    owner = work_owner.accept_owner(author, {"research_question": "Full paper",
                                     "writing_work": {"scope": "complete_manuscript"}})
    fragment = manuscript_dir(author) / "sections/results.tex"
    fragment.write_text(fragment.read_text() + "\nSOURCE_ONLY_FINAL_FRAGMENT\n")
    author.hook_state["_current_tool_call_id_being_executed"] = "prior-review-call"
    script = SourceReviewer(author)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)

    async def lose_parent_receipt(*args):
        raise OSError("parent lost child completion")

    with monkeypatch.context() as temporary:
        temporary.setattr(w_referee, "_record_review", lose_parent_receipt)
        with pytest.raises(OSError, match="parent lost child completion"):
            asyncio.run(w_referee._referee_review(author, scope="full", source_only=True))
    old = author.hook_state["writing_active_review"]["subject_artifact_id"]
    author.hook_state.pop("_current_tool_call_id_being_executed", None)
    fragment.write_text(fragment.read_text() + "\nNew scope and conclusions.\n")
    script = SourceReviewer(author)
    result = asyncio.run(w_referee._runtime_referee_review(author,
        owner_digest=owner["accepted_digest"], phase_key="final_argument:1:read:0"))
    assert result["status"] == "success", result
    assert result["subject_artifact_id"] != old
    assert author.read_artifact(old)["metadata"]["source_revision"] != result["source_revision"]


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


@pytest.mark.parametrize("case", ["revise", "approve", "changed_source", "other_author", "old_pdf", "snapshot"])
def test_resume_uses_existing_revision_request_only_on_current_author_delivery(tmp_path, case):
    from core.artifact_capabilities import save_typed_artifact
    from nodes.writing.agent_loop import _reviewed_draft_needs_author
    from nodes.writing.tests.test_author_delivery import _rendered

    author = _bound_author(tmp_path)
    author.session_id = "same-session"
    render = _rendered(author)
    scope = w_referee._manuscript_scope(author)
    producer = (State.new("writing", author.root.parent, project_id=author.project_id,
                session_id=author.session_id, project_worktree=author.project_worktree) if case == "other_author" else author)
    saved = producer.save_artifact("manuscript", "delivery", "Registered paper", metadata={
        "source_revision": render["source_revision"], "pdf_sha256": render["pdf_sha256"], "manuscript_scope": scope,
        "quality_status": "review_snapshot" if case == "snapshot" else "draft"})
    draft = author.read_artifact(saved["id"])
    subject = {"artifact_id":saved["id"], "version":draft["version"], "content_hash":draft["content_hash"],
               "pdf_variant_sha256":{"primary":"0" * 64 if case == "old_pdf" else render["pdf_sha256"]}}
    opinion = {"_composed_by":"compose_review_critique", "review_subject":subject, "manuscript_scope":scope,
               "recommended_action":{"action":"proceed" if case == "approve" else "revise"}}
    peer = State.new("_reviewer", author.root.parent, project_id=author.project_id,
                     session_id=author.session_id, project_worktree=author.project_worktree)
    recorded = save_typed_artifact(peer, artifact_type="review_critique", name="reader", content=json.dumps(opinion),
        metadata={"source_node_type":"writing", "manuscript_scope":scope, "review_subject":subject,
                  "artifact_under_review":saved["id"]})
    if case == "changed_source":
        fragment = manuscript_dir(author) / "sections/results.tex"
        fragment.write_text(fragment.read_text() + "\nNew result")
    request = _reviewed_draft_needs_author(author, {"stage":"final_argument"})
    from nodes.writing.agent_loop import _unchanged_followup_opinion
    from nodes.writing.work_owner import revision_action_stamp
    delta = {"revision_action": {"critique_id": recorded["id"], "version": 1}}
    work = {"action_start": revision_action_stamp(author, delta)}
    retained = _unchanged_followup_opinion(author, work, delta)
    assert bool(retained) == (case in {"approve", "revise"})
    assert not _unchanged_followup_opinion(author, work, {**delta, "review_timing": "current_subject"})
    assert not _unchanged_followup_opinion(author, {"action_start": "prior-evidence"}, delta)
    if case == "revise":
        assert request["critique_artifact_id"] == recorded["id"]
    else:
        assert not request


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
    receipt = author.root / "writing_compiled_preview.json"
    old = json.loads(receipt.read_text())
    section = manuscript_dir(author) / "sections/results.tex"
    section.write_text(section.read_text() + "\nCorrected numerical comparison.\n")
    current = _rendered(author)
    asyncio.run(w_render._checkpoint_author_render(author, current))
    new = json.loads(receipt.read_text())
    assert new["source_revision"] != old["source_revision"]
    assert new["source_revision"] == current["source_revision"] and new["pdf_sha256"] == current["pdf_sha256"]
    assert not author.list_artifacts("manuscript", own_only=True)
    delivery = current["compiled_preview"]
    with zipfile.ZipFile(Path(delivery["source_bundle_path"])) as project:
        assert project.read("sections/results.tex") == section.read_bytes()
    asyncio.run(w_render._checkpoint_author_render(author, current))
    assert json.loads(receipt.read_text()) == new


@pytest.mark.parametrize("loss", ["receipt", "archive", "source_package"])
def test_recovered_preview_authenticates_archived_bytes_without_submitting(tmp_path, loss):
    import json
    import zipfile
    from pathlib import Path
    from core.artifact_delivery import submission_status
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tools.w_common import paper_dir, write_json
    from nodes.writing.tools.w_render import recover_author_render

    author = _bound_author(tmp_path)
    author.hook_state["_node_work_owner"] = {"requested_pdf": True}
    report = {**_rendered(author), "render_run_id": author.run_id}
    if loss == "source_package":
        from nodes.writing.tools.w_project import capture_compilation_inputs, compile_source_snapshot
        inputs = compile_source_snapshot(author)
        observed = {"mode": "tex_recorder", "files": [{"path": path, "sha256": digest} for path, digest in inputs.items()]}
        report.update(capture_compilation_inputs(author, {"project_dependencies": observed}, inputs))
    paper = paper_dir(author)
    write_json(author, paper / "render_report.json", report)
    author.append_transcript("writing_render", ok=True, **{k: report[k] for k in
        ("render_run_id", "source_revision", "pdf_sha256")})
    asyncio.run(recover_author_render(author))
    pointer = author.root / "writing_compiled_preview.json"
    original = json.loads(pointer.read_text())
    saved_path = Path(original["pdf_path"])
    if loss == "receipt":
        pointer.write_text("{")
    elif loss == "archive":
        saved_path.write_bytes(b"damaged archive")
    else:
        (manuscript_dir(author) / "new-appendix.tex").write_text("New editable source")
        from nodes.writing.tools.w_deliver import render_freshness
        assert not render_freshness(author, report)
    asyncio.run(recover_author_render(author))
    current = json.loads(pointer.read_text())
    assert not author.list_artifacts("manuscript", own_only=True)
    if loss == "receipt":
        assert current == original
    if loss == "archive":
        assert saved_path.read_bytes() == b"damaged archive"
        assert current["pdf_path"] != original["pdf_path"]
    if loss == "source_package":
        with zipfile.ZipFile(author.project_worktree / current["source_bundle_path"]) as archive:
            assert archive.read("new-appendix.tex") == b"New editable source"
    assert (author.project_worktree / current["pdf_path"]).read_bytes() == Path(report["pdf_path"]).read_bytes()
    asyncio.run(recover_author_render(author))
    assert current == json.loads(pointer.read_text())


@pytest.mark.asyncio
async def test_normal_render_preserves_each_requested_revision_with_protected_originals(tmp_path):
    import shutil
    import zipfile
    from pathlib import Path
    from core.side_effect_contract import declare_read_only
    from core.tool_registry import execute
    from nodes.writing.tools.w_deliver import file_sha

    if not shutil.which("pdflatex"):
        pytest.skip("Requires TeX to compile two actual source revisions")
    author = _bound_author(tmp_path)
    author.session_id = "protected-originals"
    # A real checkout may already contain another author's build, diagnostics,
    # source bundle and PDF. No preview may reset or refresh those files.
    originals = {}
    for name in ("latex_build/manuscript/old.pdf", "pages.txt", "render_report.json",
                 "compilation_inputs.json", "manuscript.pdf", "manuscript-source.zip"):
        path = author.workspace_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(b'{"original":true}')
        originals[path] = path.read_bytes()
    author.project_root.mkdir(parents=True, exist_ok=True)
    record_intake(author.project_root, "Revise the supplied paper and deliver source and PDF. Preserve the original.",
                  session_id=author.session_id)
    declare_read_only(author, quote="Preserve the original.")
    plan = {"scope": "complete_manuscript", "requested_outputs": ["source", "pdf"]}
    work_owner.accept_owner(author, {"writing_work": plan})
    assert "_node_work_owner" not in author.hook_state and "_node_work_segment" not in author.hook_state
    original = author.project_worktree / "sources" / "original"
    original.mkdir()
    from PIL import Image
    Image.new("RGB", (16, 16), "blue").save(original / "memory.png")
    tex = r"\documentclass{article}\usepackage{graphicx}\begin{document}First estimate.\includegraphics{memory.png}\end{document}"
    (original / "main.tex").write_text(tex)
    project = await execute("configure_manuscript_project", author, source_path=str(original),
                            working_root="paper/revision", main_tex="main.tex", engine="pdflatex")
    assert project["status"] == "success", project
    source = manuscript_dir(author) / "main.tex"
    first = await execute("render_manuscript", author)
    before = first["compiled_preview"]
    revised = tex.replace("First estimate", "Revised estimate")
    source.write_text(revised)
    second = await execute("render_manuscript", author)
    after = second["compiled_preview"]
    assert after["status"] == "success" and after["kind"] == "compiled_preview"
    assert not author.list_artifacts("manuscript", own_only=True)
    assert after["source_revision"] != before["source_revision"] and after["pdf_sha256"] != before["pdf_sha256"]
    for capture, expected in ((before, tex), (after, revised)):
        assert file_sha(Path(capture["pdf_path"])) == capture["pdf_sha256"]
        with zipfile.ZipFile(capture["source_bundle_path"]) as bundle:
            assert bundle.read("main.tex").decode() == expected
    Image.new("RGB", (16, 16), "red").save(source.parent / "memory.png")
    third = await execute("render_manuscript", author)
    assert third["compiled_preview"]["status"] == "success"
    events = [row for row in map(json.loads, author.transcript_path.read_text().splitlines())
              if row.get("event") == "writing_preview_preserved"]
    assert len(events) == 3 and "changed_figure_files" not in events[0]
    assert events[1]["changed_figure_files"] == []
    assert [Path(p).name for p in events[2]["changed_figure_files"]] == ["memory.png"]
    assert (original / "main.tex").read_text() == tex
    assert {path: path.read_bytes() for path in originals} == originals
    for capture in (before, after, third["compiled_preview"]):
        assert Path(capture["pdf_path"]).is_relative_to(author.workspace_root)
        assert Path(capture["source_bundle_path"]).is_relative_to(author.workspace_root)


@pytest.mark.parametrize(("left", "change", "expected"), [
    (None, "argument", False), (0, "argument", False), (601, "argument", False),
    (599, "argument", True), (599, "typography", False), (599, "same_pdf", False),
    (599, "same_source", False), (599, "missing_archive", False),
    (599, "no_prior_passages", False), (599, "undated_review", False), (599, "withdrawn", True),
])
def test_timed_changed_reader_copy_uses_the_previous_real_read_cost(tmp_path, monkeypatch, left, change, expected):
    from nodes.writing.tools.w_render import _timed_review_handoff
    author = _bound_author(tmp_path)
    monkeypatch.setattr("core.research_deadline.remaining", lambda state: left)
    previous = {"sha256": "old-words", "location": {"kind": "abstract"}}
    current = [previous if change == "typography" else {**previous, "sha256": "revised-words"}]
    subject = {"id": "manuscript__old", "created_at": "2026-01-01T10:00:00+00:00",
               "metadata": {"pdf_sha256": "first-pdf", "source_revision": "first-source",
                            "final_claim_targets": [] if change == "no_prior_passages" else [previous]}}
    if change == "withdrawn":
        subject["metadata"]["final_claim_targets"].extend(current)
    critique = {"id": "review_critique__first",
                "created_at": None if change == "undated_review" else "2026-01-01T10:10:00+00:00"}
    preview = {"status": "unavailable" if change == "missing_archive" else "success",
               "pdf_sha256": "first-pdf" if change == "same_pdf" else "new-pdf",
               "source_revision": "first-source" if change == "same_source" else "new-source"}
    result = _timed_review_handoff(author, subject, critique, preview, current)
    assert bool(result) == expected
    if expected:
        assert result["observed_review_seconds"] == 600
        assert result["new_passage_digests"] == (0 if change == "withdrawn" else 1)
        assert result["removed_passage_digests"] == 1
        assert result["candidate_pdf"] == "new-pdf"
