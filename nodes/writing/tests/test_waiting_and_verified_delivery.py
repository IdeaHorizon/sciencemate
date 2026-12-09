"""Native project, actual compiler, actual exported ZIP and SM registration."""

import hashlib
import shutil
import zipfile

import pytest

from core import catalog
from core.artifact_delivery import submission_status
from core.state import State
from nodes.writing.tools import w_reading_copy as copies
from nodes.writing.tools.w_deliver import _submit_manuscript
from nodes.writing.tools.w_figures import _request_figures
from nodes.writing.tools.w_project import _configure_manuscript_project, manuscript_main
from nodes.writing.tools.w_render import _pdf_pages


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("pdflatex"), reason="real pdfLaTeX needed")
@pytest.mark.parametrize("slot", [r"\WritingFigurePending{fig:result}", r"\includegraphics{not-yet-drawn}",
                                  "Illustration in preparation"])
async def test_waiting_pdf_then_verified_delivery_reuses_only_matching_bytes(tmp_path, monkeypatch, slot):
    root = tmp_path / "project"
    paper = root / "paper"
    paper.mkdir(parents=True)
    state = State(
        run_id="waiting",
        node_type="writing",
        root=tmp_path / "run",
        project_root=root,
        project_worktree=root,
        workspace_root=paper,
        workspace_records_dir=paper,
    )
    upload = root / "sources" / "journal.zip"
    upload.parent.mkdir()
    raw = (
        r"\documentclass[twocolumn]{article}\usepackage{graphicx}\begin{document}"
        r"\section{Results}The observed value in group A was 2.75 seconds."
        r"\begin{figure}\centering " + slot +
        r"\caption{Observed times}\label{fig:result}\end{figure}\end{document}"
    )
    with zipfile.ZipFile(upload, "w") as z:
        z.writestr("article.tex", raw.replace("The observed value in group A was 2.75 seconds.", r"\input{observations}"))
        z.writestr("observations.tex", "The publisher shows a sample paragraph.")
    ready = await _configure_manuscript_project(
        state, source_path=str(upload), main_tex="article.tex", engine="pdflatex"
    )
    assert ready["status"] == "success", ready
    assert ready["source_role"] == "template"
    calls_to_child = []
    async def figure_node(_state, **kwargs):
        assert kwargs["node_type"] == "postprocess"
        assert state.list_artifacts("paper_draft") and not state.list_artifacts("manuscript")
        calls_to_child.append(kwargs["node_inputs"]["visual_requests"])
        return {"status": "success"}

    monkeypatch.setattr("shared.tools.run_node._run_node_tool", figure_node)
    intents = ["Compare times", "Compare memory use"]
    request = [{"asset_kind": "quantitative", "intent": intent} for intent in intents]
    entry = manuscript_main(state)
    untouched = entry.read_text()
    entry.write_text(r"\title{A new title}" + "\n" + untouched + "\n% author comment")
    assert (await copies._publish_reading_preview(state))["status"] == "needs_draft"
    before_text = await _request_figures(state, request)
    assert before_text["dispatched"] is False and not calls_to_child and not state.list_artifacts("paper_draft")
    entry.write_text(untouched)
    (entry.parent / "observations.tex").write_text("The observed value in group A was 2.75 seconds.")
    handoff = await _request_figures(state, request)
    batch, = calls_to_child
    assert len({item["request_id"] for item in batch}) == len(intents)
    assert all(intent in item["intent"] for item, intent in zip(batch, intents, strict=True))
    preview = handoff["reading_preview"]
    assert preview["status"] == "success", preview
    assert "preview_layout" not in preview  # No extra instructions for a clean waiting copy.
    waiting = root / preview["pdf_path"]
    before = waiting.read_bytes()
    assert "2.75" in "".join(_pdf_pages(waiting))
    item = next(e for e in catalog.build(root) if e.artifact_id == preview["artifact_id"])
    assert item.kind == "paper_draft" and not item.is_deliverable
    assert item.name.startswith("Reading preview") and preview["pdf_path"] in item.files
    assert waiting.name == "reading-preview.pdf"
    assert waiting.parent.name == hashlib.sha256(before).hexdigest()
    assert not state.list_artifacts("manuscript")
    assert not (paper / "render_report.json").exists()
    again = await copies._publish_reading_preview(state)
    assert again["reused"] and again["artifact_id"] == preview["artifact_id"]
    assert entry.read_text() == untouched
    # The child owns figures/, not paper/. Writing imports a finished PDF
    # without rerendering its pixels or sending a second paid job.
    from PIL import Image
    from nodes.writing.tools.w_visual import _copy_source_figure

    produced = root / "figures" / "times.pdf"
    produced.parent.mkdir(exist_ok=True)
    Image.new("RGB", (32, 16), "navy").save(produced)
    attached = await _copy_source_figure(state, path=str(produced))
    assert attached["status"] == "success" and attached["transfer"] == "original"
    assert attached["first_page_width_mm"] == pytest.approx(32 * 25.4 / 72, abs=.1)
    included = attached["project_path"]
    assert (entry.parent / included).read_bytes() == produced.read_bytes()
    entry.write_text(untouched.replace(slot, r"\includegraphics[width=8mm]{" + included + "}"))
    calls = []
    real = copies._build

    async def counted(*args):
        calls.append(args[-1])
        return await real(*args)

    monkeypatch.setattr(copies, "_build", counted)
    delivered = await _submit_manuscript(state, verified_pdf=True)
    assert delivered["status"] == "success", delivered
    artifact_id = delivered["artifact"]["id"]
    record = state.read_artifact(artifact_id)
    meta = record["metadata"]
    assert meta["rebuild_verified"] and submission_status(record, root)["registered"]
    final = (root / meta["pdf_path"]).read_bytes()
    assert final != before and waiting.read_bytes() == before
    bundle = root / meta["source_bundle_path"]
    assert (
        meta["verified_bundle_sha256"]
        == "sha256:" + hashlib.sha256(bundle.read_bytes()).hexdigest()
    )
    with zipfile.ZipFile(bundle) as z:
        assert z.read("article.tex") == entry.read_bytes()
        assert z.read(included) == produced.read_bytes()
        scope = delivered["reader_package"]
        assert scope["sha256"] == meta["verified_bundle_sha256"]
        assert scope["member_count"] == len(z.namelist())
        assert set(scope["members"]) == set(z.namelist())
        assert upload.name not in scope["members"]
    from nodes.writing.tools.w_referee import _matching_reader_package, _request_identity

    subject = {key: meta[key] for key in ("source_revision", "pdf_sha256")}
    assert _matching_reader_package(state, subject) == {
        **scope, "artifact_id": artifact_id, "version": record["version"],
    }
    assert _matching_reader_package(state, {**subject, "pdf_sha256": "different"}) is None
    args = dict(focus="", paths=None, target_ids=None, previous_critique_id=None,
                response_path=None, scope="auto")

    def review_identity(sha):
        return _request_identity(state, {**subject, "reader_package_sha256": sha},
                                 {"revision": "same-evidence"}, **args)

    assert review_identity(scope["sha256"]) != review_identity("different ZIP for the same PDF")
    with zipfile.ZipFile(upload) as z:
        assert z.read("article.tex").decode() == untouched
        assert z.read("observations.tex") == b"The publisher shows a sample paragraph."
    assert calls == ["writing-independent-rebuild"]
    import nodes.writing.tools.w_render as renderer

    original_render = renderer.render_current

    async def unexpected(*args, **kwargs):
        pytest.fail("An unchanged primary PDF was compiled again")

    monkeypatch.setattr(renderer, "render_current", unexpected)
    from nodes.writing.agent_loop import _export_actual

    assert (await _submit_manuscript(state))["rebuild_verified"]
    state.hook_state["_node_work_owner"] = {"requested_pair": True}
    work = {"stage": "export"}
    assert (await _export_actual(state, work))["rebuild_verified"]
    assert work["delivery"]["rebuild_verified"]
    assert calls == ["writing-independent-rebuild"]
    # A changed editable asset alters the real ZIP even when it did not change the PDF.
    fresh = entry.parent / "analysis-notes.txt"
    fresh.write_text("New explanatory material.")
    completed = state.artifact_head(artifact_id).version

    async def outage(*args):
        return {"status": "error", "error": "compiler unavailable"}

    monkeypatch.setattr(copies, "_build", outage)
    monkeypatch.setattr(renderer, "render_current", original_render)
    failure = await _submit_manuscript(state, verified_pdf=True)
    assert failure["status"] == "error" and failure["stage"] == "source_rebuild"
    assert state.artifact_head(artifact_id).version == completed
    work["followup_index"] = 1
    fallback = await _export_actual(state, work)
    assert fallback["delivery_format"] == "source_only" and not fallback["rebuild_verified"]
    assert "compiler unavailable" in work["delivery"]["pdf_verification_error"]
    assert waiting.read_bytes() == before


@pytest.mark.asyncio
async def test_existing_project_can_correct_its_source_role(tmp_path):
    from nodes.writing.tests.test_author_sources import _state

    state = _state(tmp_path)
    source = state.project_worktree / "paper" / "example"
    source.mkdir(parents=True)
    entry = source / "main.tex"
    body = r"\documentclass{article}\begin{document}Existing text.\end{document}"
    entry.write_text(body, encoding="utf-8")
    template = await _configure_manuscript_project(state, source_path=str(source),
                                                   source_role="template")
    assert template["source_role"] == "template"
    assert (await _configure_manuscript_project(state, source_path=str(source)))["source_role"] == "template"
    manuscript = await _configure_manuscript_project(state, source_path=str(source),
                                                     source_role="manuscript")
    assert manuscript["source_role"] == "manuscript"
    assert "template_body_digest" not in manuscript
    assert entry.read_text(encoding="utf-8") == body


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["unknown", "pause", "cancelled"])
async def test_unsettled_preview_preserves_status_before_figure_dispatch(tmp_path, monkeypatch, status):
    from unittest.mock import AsyncMock
    from nodes.writing.tests.test_author_sources import _state

    preview = {"status": status, "staging_path": "/original/compile"}
    monkeypatch.setattr(copies, "preview_before_figure_wait", AsyncMock(return_value=preview))
    dispatch = AsyncMock()
    monkeypatch.setattr("shared.tools.run_node._run_node_tool", dispatch)
    request = [{"asset_kind": "quantitative", "intent": "Compare the observed groups"}]
    result = await _request_figures(_state(tmp_path), request)
    assert result == {**preview, "dispatched": False}
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["unknown", "pause", "cancelled", "timeout"])
async def test_final_export_reuses_its_receipt_and_falls_back_only_after_timeout(
        tmp_path, monkeypatch, status):
    from unittest.mock import AsyncMock
    from nodes.writing.agent_loop import _export_actual
    from nodes.writing.tests.test_author_sources import _state

    state = _state(tmp_path)
    state.hook_state["_node_work_owner"] = {"requested_pair": True}
    work = {"stage": "export"}
    proof = {"status": status, "staging_path": "/original/compile"}
    source = {"status": "success", "delivery_format": "source_only", "source_bundle_path": "source.zip"}
    submit = AsyncMock(side_effect=[proof, source] if status == "timeout" else [proof])
    monkeypatch.setattr("nodes.writing.tools.w_deliver._submit_manuscript", submit)
    delivery = await _export_actual(state, work)
    replay = await _export_actual(state, work)
    assert replay["status"] == delivery["status"]
    assert submit.await_args_list[0].kwargs["verified_pdf"]
    if status == "timeout":
        assert submit.await_count == 2
        assert submit.await_args_list[1].kwargs["source_only"]
        assert replay["delivery_format"] == "source_only" and replay["pdf_verification_error"]
    else:
        assert replay["status"] == status and replay["staging_path"] == proof["staging_path"]
        assert submit.await_count == 1
