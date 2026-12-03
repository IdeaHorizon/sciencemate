"""Real-file export and runtime observations are independent of quality paperwork."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from core.loop_hooks import get_loop_hook, run_on_end
from core.task_outcome import record_task_outcome, task_outcome
from nodes.writing import completion
from nodes.writing.tests.test_author_delivery import _native_reviewer, _rendered
from nodes.writing.tests.test_w_rebuild import _state
from nodes.writing.tools import w_brief, w_deliver, w_referee, w_render
from nodes.writing.tools.w_common import paper_dir


@pytest.mark.parametrize("prior_outcome", [None, "failed"])
def test_actual_source_exports_without_brief_notes_reason_or_quality_permission(tmp_path, prior_outcome):
    state = _state(tmp_path)
    paper = paper_dir(state)
    for name in ("brief.yaml", "author_notes.md", "render_report.json"):
        (paper / name).unlink(missing_ok=True)
    if prior_outcome:
        record_task_outcome(state, prior_outcome, detail="Independent observed task outcome")
    before = task_outcome(state)
    result = asyncio.run(w_deliver._submit_manuscript(state, quality_status="author_working_stage"))
    assert result["status"] == "success" and result["delivery_format"] == "source_only"
    assert "task_outcome" not in result and task_outcome(state) == before
    metadata = state.read_artifact(result["artifact"]["id"])["metadata"]
    assert metadata["title"] is None and metadata["genre"] is None
    assert metadata["author_notes_path"] is None and not metadata["brief_provided"]
    assert metadata["quality_status"] == "author_working_stage"
    assert metadata["quality_status_basis"] == "author_declared"
    assert metadata["pdf_path"] is None and metadata["visual_review"] == "unverified"
    assert metadata["review_status"] == "unverified" and "native_review" not in metadata
    assert not (paper / "brief.yaml").exists() and not (paper / "author_notes.md").exists()


def test_incomplete_real_review_does_not_block_files_or_manufacture_passes(tmp_path, monkeypatch):
    state = _state(tmp_path)
    _rendered(state)
    _native_reviewer(state, monkeypatch, score=None, claims=False, visual=False)
    review = asyncio.run(w_referee._referee_review(state))
    assert review["status"] == "success" and review["review_observations"]
    result = asyncio.run(w_deliver._submit_manuscript(state, quality_status="ready"))
    assert result["status"] == "success" and "task_outcome" not in result
    metadata = state.read_artifact(result["artifact"]["id"])["metadata"]
    assert metadata["quality_status_basis"] == "author_declared"
    assert metadata["review_status"] == "bound" and metadata["native_review"]["review_incomplete"]
    assert metadata["final_claim_coverage"]["incomplete"] and not metadata["referee_scores"]
    assert metadata["visual_review"] == "unverified" and not metadata["visual_pages_seen"]
    assert metadata["known_gaps"] and task_outcome(state) is None


def test_malformed_optional_report_does_not_erase_real_pdf_or_create_native_proof(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    (paper_dir(state) / "referee_report.json").write_text('{"invalid":')
    result = asyncio.run(w_deliver._submit_manuscript(state, quality_status="ready"))
    assert result["status"] == "success" and result["delivery_format"] == "pdf"
    metadata = state.read_artifact(result["artifact"]["id"])["metadata"]
    assert metadata["review_status"] == "unverified" and "native_review" not in metadata
    assert any("JSONDecodeError" in gap for gap in metadata["known_gaps"])


def test_end_observation_cannot_reenter_mutate_task_outcome_or_require_submission(tmp_path, monkeypatch):
    state = _state(tmp_path)
    record_task_outcome(state, "partial", detail="Actual task result independent of author stage")
    before = dict(state.hook_state)
    hook = get_loop_hook("writing_delivery_observation")
    assert hook.on_end and not hook.on_completion_admission and not hook.on_before_finish
    context = SimpleNamespace(state=state)
    result = SimpleNamespace(status="completed", final_text="Current work delivered")
    asyncio.run(run_on_end([hook], context, result))
    assert state.hook_state == before and result.status == "completed"
    assert asyncio.run(completion.writing_delivery_observations(state))["observations"]

    async def unavailable(_state):
        raise ValueError("A broken quality observer")

    monkeypatch.setattr(completion, "writing_delivery_observations", unavailable)
    asyncio.run(run_on_end([hook], context, result))
    assert state.hook_state == before and result.status == "completed"
    events = [json.loads(line) for line in (state.root / "transcript.jsonl").read_text().splitlines()]
    assert events[-1]["event"] == "writing_delivery_observed"
    assert events[-1]["observation_status"] == "unavailable"


@pytest.mark.parametrize("status", ["unknown", "cancelled", "pause"])
@pytest.mark.parametrize("with_brief", [True, False])
def test_render_propagates_original_pdf_owner_without_followup_diagnosis(tmp_path, monkeypatch, status, with_brief):
    from shared.tools.library import latex
    state = _state(tmp_path)
    original = _rendered(state)
    report = (paper_dir(state) / "render_report.json").read_bytes()
    if not with_brief:
        (paper_dir(state) / "brief.yaml").unlink()
    outcome = {"status": status, "owner": {"run_id": "original-owner", "tool_call_id": "original-call"},
               "receipt": {"process_tree": "unconfirmed"}}
    if status == "unknown":
        outcome.update(outcome="unknown", do_not_resubmit=True, safe_to_retry=False)

    async def compile_result(*args, **kwargs):
        assert kwargs["project_cwd"] == "main" and kwargs["record_dependencies"] is True
        return outcome

    monkeypatch.setattr(latex, "_compile_latex", compile_result)
    assert asyncio.run(w_render._render_manuscript(state)) is outcome
    assert (paper_dir(state) / "render_report.json").read_bytes() == report
    assert original["status"] == "success"  # An older report is not rewritten as broken.


@pytest.mark.parametrize("status", ["unknown", "cancelled", "pause"])
def test_brief_does_not_resume_or_rediagnose_an_existing_pdf_measurement(tmp_path, monkeypatch, status):
    from shared.lib import pdf_toolchain
    state = _state(tmp_path)
    outcome = {"status": status, "owner": {"operation_id": "original-measurement"}, "works": None}
    if status == "unknown":
        outcome.update(outcome="unknown", do_not_resubmit=True, safe_to_retry=False)

    async def measurement(*args, **kwargs):
        pytest.fail("Saving author working memory must not execute a measurement")

    monkeypatch.setattr(pdf_toolchain, "ensure_measured", measurement)
    monkeypatch.setattr(pdf_toolchain, "read_record", lambda: outcome)
    monkeypatch.setattr(pdf_toolchain, "describe", lambda *_: pytest.fail("Unknown must not become a toolchain diagnosis"))
    result = asyncio.run(w_brief._write_brief(state, genre="sci_article_en", title="Actual working title"))
    assert result["status"] == "success"
    assert pdf_toolchain.read_record() is outcome
    assert "Not checked" in result["pdf_toolchain"]


def test_writable_report_does_not_certify_compilation_or_expose_unrelated_pdfs(tmp_path):
    from nodes.writing.tools.w_common import write_json
    state = _state(tmp_path)
    render = _rendered(state)
    render["render_run_id"] = state.run_id
    write_json(state, paper_dir(state) / "render_report.json", render)
    unrelated = paper_dir(state) / "source-reference-paper.pdf"
    unrelated.write_bytes(b"%PDF unrelated source article")
    facts = asyncio.run(completion.writing_delivery_observations(state))
    pdfs = [item for item in facts["available_files"] if item["kind"] == "pdf"]
    assert len(pdfs) == 1 and pdfs[0]["path"] == render["pdf_path"]
    assert pdfs[0]["basis"] == "observed_file" and not pdfs[0]["current"]
    # Only the protected runtime event of this actual run establishes an
    # executed render; the report's model-editable run_id/hash cannot do so.
    state.append_transcript("writing_render", ok=True, render_run_id=state.run_id,
        source_revision=render["source_revision"], pdf_path=render["pdf_path"], pdf_sha256=render["pdf_sha256"])
    facts = asyncio.run(completion.writing_delivery_observations(state))
    assert next(item for item in facts["available_files"] if item["kind"] == "pdf")["basis"] == "current_render"
    # A second run sharing this paper directory cannot inherit that execution.
    state.run_id = "different-run"
    facts = asyncio.run(completion.writing_delivery_observations(state))
    assert not next(item for item in facts["available_files"] if item["kind"] == "pdf")["current"]


@pytest.mark.parametrize("unavailable", ["checks", "report", "event"])
def test_successful_render_keeps_real_output_when_quality_observation_fails(tmp_path, monkeypatch, unavailable):
    from pathlib import Path
    from shared.tools.library import latex
    state = _state(tmp_path)
    _rendered(state)
    # Existing entrypoints compile without a brief or a new scaffold migration.
    (paper_dir(state) / "brief.yaml").unlink()
    source = paper_dir(state) / "manuscript" / "main.tex"
    original_source = source.read_bytes()

    async def compiled(*args, **kwargs):
        output = state.root / "actual-output.pdf"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b"%PDF-1.4 isolated output contract fixture")
        return {"status": "success", "pdf_path": str(output)}

    def broken(*args, **kwargs):
        raise ValueError("Optional observation unavailable")

    monkeypatch.setattr(latex, "_compile_latex", compiled)
    monkeypatch.setattr(w_render, "_pdf_pages", lambda *_: ["Actual compiler output fixture"])
    monkeypatch.setattr(w_render, "hard_lines", broken if unavailable == "checks" else lambda *_: {"passed": True})
    if unavailable == "report":
        old = w_render.write_json
        monkeypatch.setattr(w_render, "write_json", lambda state, path, value: broken() if path.name == "render_report.json" else old(state, path, value))
    if unavailable == "event":
        old = state.append_transcript
        monkeypatch.setattr(state, "append_transcript", lambda event, **kwargs: broken() if event == "writing_render" else old(event, **kwargs))
    result = asyncio.run(w_render._render_manuscript(state))
    assert result["status"] == "success" and Path(result["pdf_path"]).is_file()
    assert result["pdf_sha256"] == w_deliver.file_sha(result["pdf_path"])
    assert source.read_bytes() == original_source
    if unavailable == "checks":
        assert result["hard_lines"]["passed"] is None
        assert result["hard_lines"]["assessment"] == "unavailable"
    else:
        assert result["recording_observations"]


@pytest.mark.requires_symlink
@pytest.mark.parametrize("kind", ["source", "pdf"])
@pytest.mark.parametrize("destination", ["control", "other_project", "owned_output"])
def test_old_runtime_event_does_not_grant_a_new_output_symlink_target(tmp_path, monkeypatch, kind, destination):
    from pathlib import Path
    from nodes.writing.tools.w_common import write_json
    state = _state(tmp_path)
    render = _rendered(state)
    render["render_run_id"] = state.run_id
    write_json(state, paper_dir(state) / "render_report.json", render)
    state.append_transcript("writing_render", ok=True, render_run_id=state.run_id,
        source_revision=render["source_revision"], pdf_path=render["pdf_path"], pdf_sha256=render["pdf_sha256"])
    original = Path(render["pdf_path"]) if kind == "pdf" else paper_dir(state) / "manuscript/main.tex"
    directory = {"control": state.root / "approvals", "other_project": tmp_path / "another-project/paper",
                 "owned_output": paper_dir(state) / "author-output"}[destination]
    target = directory / original.name
    target.parent.mkdir(parents=True, exist_ok=True)
    # Identical bytes and the old runtime path/hash cannot authorize the new
    # target. These are isolated temporary fixtures, never real control data.
    target.write_bytes(original.read_bytes())
    original.unlink()
    original.symlink_to(target)
    original_sha = w_deliver.file_sha
    reads = []

    def checked_sha(path):
        if path is not None:
            resolved = Path(path).resolve()
            reads.append(resolved)
            if destination != "owned_output":
                assert resolved != target.resolve(), "Out-of-domain target must be rejected before bytes are read"
        return original_sha(path)

    monkeypatch.setattr(w_deliver, "file_sha", checked_sha)
    facts = asyncio.run(completion.writing_delivery_observations(state))
    paths = {item["path"] for item in facts["available_files"]}
    assert "task_outcome" not in facts
    if destination == "owned_output":
        assert str(target.resolve()) in paths and target.resolve() in reads
    else:
        assert str(target.resolve()) not in paths and target.resolve() not in reads
        assert any("outside" in item for item in facts["observations"])
        # The other actual file remains available; no global stop or permit.
        assert any(item["kind"] != kind for item in facts["available_files"])


def test_checkpoint_preserves_author_choice_without_inheriting_scientific_approval(tmp_path):
    state = _state(tmp_path)
    _rendered(state)
    chosen = asyncio.run(w_deliver._submit_manuscript(state, quality_status="ready"))
    checkpoint = asyncio.run(w_deliver._submit_manuscript(state))
    assert chosen["quality_status_basis"] == "author_declared"
    assert checkpoint["quality_status"] == "ready"
    assert checkpoint["quality_status_basis"] == "prior_author_declaration"
    assert checkpoint["author_stage_reference"]["version"] == chosen["artifact"]["version"]
    assert checkpoint["review_status"] == "unverified"
    # A current source-only export has a different subject from the paired PDF.
    other = asyncio.run(w_deliver._submit_manuscript(state, source_only=True))
    assert other["quality_status"] == "draft" and not other["author_stage_applies_to_export"]
    assert other["author_stage_reference"]["pdf_sha256"] == checkpoint["author_stage_reference"]["pdf_sha256"]
    withdrawn = asyncio.run(w_deliver._submit_manuscript(state, quality_status="needs_research"))
    again = asyncio.run(w_deliver._submit_manuscript(state))
    assert again["author_stage_reference"]["version"] == withdrawn["artifact"]["version"]
    assert again["quality_status"] == "needs_research"
