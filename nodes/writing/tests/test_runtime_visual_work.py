"""Real bitmap transport and runtime recovery contracts; no science quality claim."""

from core import cancellation as _test_cancellation
import asyncio
import json
from pathlib import Path

import pytest

from core.cancellation import RunCancelled
from core.tool_registry import execute
from nodes.writing import visual_work
from nodes.writing.tools import w_visual
from nodes.writing.tests.test_final_visual_document import document  # noqa: F401
from shared.tools.library import visual_source


def runtime_document(document):
    author, render, payloads = document
    author.hook_state.pop("_current_tool_call_id_being_executed", None)
    return author, render, payloads


def test_runtime_entry_sends_real_pages_once_and_recovers_same_receipts(document):
    author, render, payloads = runtime_document(document)
    first = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    assert first["completed"] and first["pages_observed"] == list(range(1, 8))
    assert [len(p["messages"][1]["content"]) - 1 for p in payloads] == [2, 2, 2, 1]
    assert all(p["max_tokens"] == 12000 for p in payloads)
    for batch in first["batches"]:
        assert batch["tool_call_id"] is None
        assert batch["invocation_identity"]["origin"] == "runtime_phase"
        assert batch["source_sha256"] == render["pdf_sha256"].removeprefix("sha256:")
    for _ in range(2):
        restored = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
        assert restored["reused_runtime_phase"] and restored["whole_document_observed"]
    assert len(payloads) == 4
    events = [json.loads(line) for line in author.transcript_path.read_text().splitlines()]
    assert not any(row.get("event") == "tool_call" for row in events)
    assert sum(row.get("event") == "runtime_visual_phase_finished" for row in events) == 1


def test_lost_outer_result_after_saved_operation_does_not_pay_again(document, monkeypatch):
    author, _, payloads = runtime_document(document)
    write = visual_work.write_snapshot
    first = True

    def lost(path, value):
        nonlocal first
        write(path, value)
        if value.get("result") and first:
            first = False
            raise OSError("Lost result after actual visual work saved")

    monkeypatch.setattr(visual_work, "write_snapshot", lost)
    with pytest.raises(OSError, match="Lost result"):
        asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    restored = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    assert restored["whole_document_observed"] and len(payloads) == 4
    events = [json.loads(line) for line in author.transcript_path.read_text().splitlines()]
    assert sum(row.get("event") == "runtime_visual_phase_finished" for row in events) == 1


def test_request_without_result_remains_unknown_without_another_paid_call(document, monkeypatch):
    author, _, payloads = runtime_document(document)
    write = visual_source._write_json
    first = True

    def lost(path, value):
        nonlocal first
        if path.name == "result.json" and value.get("wire_request_sha256") and first:
            first = False
            raise OSError("Provider response could not be persisted")
        write(path, value)

    monkeypatch.setattr(visual_source, "_write_json", lost)
    with pytest.raises(OSError, match="could not be persisted"):
        asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    # Even if that request file is unreadable and the outer phase has no result,
    # its actual same-PDF intent still owns the uncertain operation.
    request = next((author.root / "visual_inspections").glob("*/request.json"))
    request.write_text("{unreadable original request")
    renamed_before_collection = asyncio.run(visual_work.inspect_final_document(author, "renamed_before_result_collection"))
    assert renamed_before_collection["status"] == "unknown" and len(payloads) == 1
    for _ in range(2):
        restored = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
        assert restored["status"] == "unknown" and restored["do_not_resubmit"]
        assert restored["continuation"] == "return_observation"
        assert not restored["completed"] and restored["pages_unobserved"] == list(range(1, 8))
    assert len(payloads) == 1
    renamed = asyncio.run(visual_work.inspect_final_document(author, "after_layout_without_actual_change"))
    assert renamed["status"] == "unknown" and renamed["do_not_resubmit"]
    assert renamed["prior_unconfirmed_requests"] and len(payloads) == 1

    # A genuinely new rendered document is new work, not a renamed retry.
    import pypdfium2 as pdfium
    from nodes.writing.tools.w_common import paper_dir, write_json
    from nodes.writing.tools.w_deliver import capture_render_binding
    render = json.loads((paper_dir(author) / "render_report.json").read_text())
    pdf = pdfium.PdfDocument.new()
    for _ in range(8):
        page = pdf.new_page(180, 240)
        page.close()
    pdf.save(render["pdf_path"]); pdf.close()
    (paper_dir(author) / "pages.txt").write_text("\f".join(f"New actual page{i}" for i in range(1, 9)))
    render.update(pages=8, **capture_render_binding(author, render["pdf_path"]))
    write_json(author, paper_dir(author) / "render_report.json", render)
    changed = asyncio.run(visual_work.inspect_final_document(author, "after_actual_new_PDF"))
    assert changed["whole_document_observed"] and len(payloads) == 5


def test_real_existing_document_observation_is_reused_without_new_model_work(document):
    author, _, payloads = document
    assert asyncio.run(execute("inspect_manuscript", author))["completed"]
    assert len(payloads) == 2
    author.hook_state.pop("_current_tool_call_id_being_executed", None)
    restored = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    assert restored["reused_existing_observation"] and restored["whole_document_observed"]
    assert len(payloads) == 2


def test_final_document_reuses_direct_page_reads_but_completes_a_crop(document):
    from nodes.writing.agent_loop import _layout_observations

    author, render, payloads = document
    for pages, crop in (([1, 2, 3, 4], None), ([5, 6], None), ([7], [0, 0, 0.5, 0.5])):
        result = asyncio.run(execute("inspect_visual_source", author, path=render["pdf_path"],
            pages=pages, crop=crop, question="Locate visible clipping on these pages."))
        assert result["completed"]
    author.hook_state.pop("_current_tool_call_id_being_executed", None)
    report = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    fresh_pages = [image["page"] for batch in report["batches"]
                   if batch["invocation_identity"].get("origin") == "runtime_phase"
                   for image in batch["images"]]
    assert fresh_pages == [7] and len(payloads) == 4 and report["whole_document_observed"]
    projected = _layout_observations(report)
    assert projected["pages_observed"] == list(range(1, 8))
    for batch, shown in zip(report["batches"], projected["batches"], strict=True):
        assert shown["observations"] == batch["observations"] and Path(shown["inspection_path"]).is_file()
        assert "wire_request_sha256" not in shown and "png_sha256" not in shown["images"][0]
    again = asyncio.run(visual_work.inspect_final_document(author, "after_layout"))
    assert again["reused_existing_observation"] and len(payloads) == 4


def test_source_change_after_a_batch_never_certifies_new_working_source(document, monkeypatch):
    author, _, payloads = runtime_document(document)
    observe = w_visual._observe_visual_source

    async def change(*args, **kwargs):
        result = await observe(*args, **kwargs)
        source = author.project_worktree / "paper/manuscript/sections/results.tex"
        source.write_text(source.read_text() + "\nActual later scientific edit\n")
        return result

    monkeypatch.setattr(w_visual, "_observe_visual_source", change)
    result = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    assert result['completed'] and result['recorded_subject_unchanged']
    assert result['pages_unobserved'] == [] and len(payloads) == 4
    assert result['render_binding_observation']['matches_working_revision_at_observation'] is False
    original = asyncio.run(visual_work.inspect_final_document(author, 'final_pages'))
    assert original['reused_runtime_phase'] and len(payloads) == 4


def test_corrupt_runtime_record_never_starts_fresh_visual_work(document):
    author, _, payloads = runtime_document(document)
    asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    path = next((author.root / "runtime_visual_phases").glob("*/phase.json"))
    path.write_text("{corrupt")
    result = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    assert result["status"] == "unknown" and not result["completed"]
    assert path.read_text() == "{corrupt" and len(payloads) == 4


def test_missing_actual_pdf_and_stop_do_not_create_visual_requests(document):
    author, render, payloads = runtime_document(document)
    Path(render["pdf_path"]).unlink()
    result = asyncio.run(visual_work.inspect_final_document(author, "final_pages"))
    assert result["status"] == "unavailable" and not payloads
    _test_cancellation.execution_for(author).interrupt({"reason": "Actual Stop"})
    with pytest.raises(RunCancelled):
        asyncio.run(visual_work.inspect_final_document(author, "after_stop"))
    assert not payloads and not (author.root / "runtime_visual_phases").exists()


@pytest.mark.asyncio
async def test_two_live_runtime_phases_reuse_pixels_instead_of_duplicate_requests(document):
    author, _, payloads = runtime_document(document)
    first, second = await asyncio.gather(
        visual_work.inspect_final_document(author, "final_pages"),
        visual_work.inspect_final_document(author, "another_actual_layout_stage"))
    assert first["completed"] and second["completed"]
    assert second["reused_existing_observation"] and len(payloads) == 4


@pytest.mark.asyncio
async def test_actual_stop_during_vision_request_returns_to_the_original_owner(document, monkeypatch):
    from core import cancellation
    from core.llm import LLMClient
    author, _, payloads = runtime_document(document)
    entered = asyncio.Event()

    async def waiting(self, payload, **kwargs):
        payloads.append(payload)
        entered.set()
        while not cancellation.current_signal():
            await asyncio.sleep(0.01)
        cancellation.check("actual-runtime-vision-request")

    monkeypatch.setattr(LLMClient, "_post_with_retry", waiting)
    work = asyncio.create_task(visual_work.inspect_final_document(author, "final_pages"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    _test_cancellation.execution_for(author).interrupt({"reason": "Actual Stop during final-pixel work"})
    with pytest.raises(RunCancelled):
        await asyncio.wait_for(work, timeout=5)
    assert len(payloads) == 1
    with pytest.raises(RunCancelled):
        await visual_work.inspect_final_document(author, "retry_after_stop")
    assert len(payloads) == 1


def test_document_tail_precedes_body_and_long_revisions_can_cover_remaining_pages():
    first = visual_work._remaining_document_pages(45, [])
    assert len(first) == 40 and first[:4] == [1, 2, 44, 45]
    second = visual_work._remaining_document_pages(45, first)
    assert set(first + second) == set(range(1, 46)) and not set(first) & set(second)


def test_confirmed_truncation_keeps_tail_and_splits_only_the_failed_pair(document, monkeypatch):
    from core.llm import LLMClient
    author, _, payloads = runtime_document(document)
    transport = LLMClient._post_with_retry
    calls = 0
    async def truncate_pair(self, payload, **kwargs):
        nonlocal calls
        calls += 1
        raw = await transport(self, payload, **kwargs)
        if calls == 3:
            raw["choices"][0]["finish_reason"] = "length"
        return raw
    monkeypatch.setattr(LLMClient, "_post_with_retry", truncate_pair)
    result = asyncio.run(visual_work.inspect_final_document(author, "final_document"))
    assert result["pages_observed"] == list(range(1, 8))
    operation = json.loads(Path(result["inspection_path"]).read_text())
    assert [batch["invocation_identity"]["batch_pages"] for batch in operation["batches"]] == [
        [1, 2], [6, 7], [3, 4], [5], [3], [4]]
    assert len(payloads) == 6
