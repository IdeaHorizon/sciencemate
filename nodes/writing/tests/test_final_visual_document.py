"""Actual page conversion/transport/receipt tests, never paper-quality evidence."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path

import pypdfium2 as pdfium
import pytest

from core import model_roles
from core.llm import LLMClient
from core.tool_registry import execute
from nodes.writing.tests.test_author_delivery import _rendered
from nodes.writing.tests.test_project_native_review import _bound_author
from nodes.writing.tests.test_rebuttable_review import _reviewer
from nodes.writing.tools import w_visual
from nodes.writing.tools.w_common import paper_dir, write_json
from nodes.writing.tools.w_deliver import capture_render_binding, _submit_manuscript
from shared.tools.library import visual_source


@pytest.fixture
def document(tmp_path, monkeypatch):
    author = _bound_author(tmp_path)
    render = _rendered(author)
    pdf = Path(render["pdf_path"])
    doc = pdfium.PdfDocument.new()
    for _ in range(7):
        page = doc.new_page(180, 240)
        page.close()
    doc.save(str(pdf)); doc.close()
    (paper_dir(author) / "pages.txt").write_text("\f".join(f"Actual page{i}" for i in range(1, 8)))
    render.update(pages=7, **capture_render_binding(author, pdf))
    write_json(author, paper_dir(author) / "render_report.json", render)
    author.hook_state["_current_tool_call_id_being_executed"] = "same-provider-alias"
    author._tool_dispatches = {"same-provider-alias": "original-host-visual-dispatch"}
    monkeypatch.setattr(model_roles, "_installed", True)
    monkeypatch.setattr(model_roles, "_bindings", {"visual_review": model_roles.RoleBinding(
        role="visual_review", provider="openai_compatible", model="fixture-image-model",
        base_url="https://vision.example/v1")})
    monkeypatch.setenv("LLM_STREAM", "0")
    payloads = []

    async def transport(self, payload, **kwargs):
        payloads.append(payload)
        return {"model": "fixture-image-model", "choices": [{"message": {
            "role": "assistant", "content": "Only the attached actual page pixels are observed; no scientific truth claim."},
            "finish_reason": "stop"}], "usage": {"total_tokens": 5}}

    monkeypatch.setattr(LLMClient, "_post_with_retry", transport)
    return author, render, payloads


def test_reviewer_assigned_a_task_can_select_a_saved_paper_with_the_same_identity_as_its_opinion(document):
    author, render, payloads = document
    exported = asyncio.run(_submit_manuscript(author))
    identifier = exported["artifact"]["id"]
    peer = _reviewer(author)
    peer.hook_state["node_inputs"] = {"task": "Review the revised paper."}
    missing = asyncio.run(execute("inspect_manuscript", peer, pages=[7]))
    assert "artifact_under_review" in missing["error"] and not payloads
    result = asyncio.run(execute("inspect_manuscript", peer, pages=[7], artifact_under_review=identifier))
    assert result["completed"] and result["pages_observed"] == [7], result
    subject = result["recorded_subject"]
    assert subject["artifact_id"] == identifier and subject["pdf_sha256"] == render["pdf_sha256"]
    assert Path(subject["pdf_path"]).samefile(exported["pdf_path"])
    peer.hook_state["node_inputs"] = {"artifact_id": "a-different-assignment"}
    wrong = asyncio.run(execute("inspect_manuscript", peer, pages=[7], artifact_under_review=identifier))
    assert wrong["status"] == "error" and len(payloads) == 1


def test_parent_receives_the_saved_exports_page_scope_without_reading_author_history(document, tmp_path):
    from core.harness import NodeHarness
    from core.state import State
    from nodes.writing.completion import writing_delivery_observations
    from shared.tools import run_node as dispatch

    author, render, _ = document
    assert asyncio.run(execute("inspect_manuscript", author, pages=[1]))["completed"]
    assert asyncio.run(execute("inspect_visual_source", author, path=render["pdf_path"], pages=[3],
                               question="Locate any clipped text on page three."))["completed"]
    exported = asyncio.run(_submit_manuscript(author))
    assert exported["status"] == "success"
    facts = asyncio.run(writing_delivery_observations(author))
    assert facts["visual_review"] == "partial" and facts["visual_pages_seen"] == [1, 3]
    parent = State.new("_orchestrator", tmp_path / "parent", project_worktree=author.project_worktree)
    summary = {"run_id": author.run_id, "state_dir": str(author.root), "status": "completed",
               "artifacts": [exported["artifact"]], "project_workspace": {"paths": []}}
    out = dispatch._finish_child(parent, "writing", {}, summary, NodeHarness(node_type="writing"), None)
    observations = out["current_delivery"]["submitted_observations"]
    assert len(observations) == 1 and observations[0]["artifact_id"] == exported["artifact"]["id"]
    assert observations[0]["facts"]["pdf_sha256"] == render["pdf_sha256"]
    assert observations[0]["facts"]["pages"] == 7 and observations[0]["facts"]["visual_pages_seen"] == [1, 3]
    assert observations[0]["facts"]["author_inspect_visual_source_pages"] == [3]
    assert observations[0]["facts"]["known_gaps"] == exported["known_gaps"]
    assert any("partial" in gap for gap in exported["known_gaps"])
    compact = dispatch._compact_run_node_result(json.dumps(out))
    assert json.loads(compact.split("\n", 1)[1])["current_delivery"]["submitted_observations"] == observations


def test_final_document_sends_seven_real_pages_in_distinct_batches_and_saves_exact_scope(document):
    author, render, payloads = document
    result = asyncio.run(execute("inspect_manuscript", author))
    assert result["status"] == "success", result
    assert result["whole_document_observed"] and result["pages_unobserved"] == []
    assert result["pages_observed"] == list(range(1, 8))
    assert len(payloads) == 2
    assert [len(x["messages"][1]["content"]) - 1 for x in payloads] == [4, 3]
    assert len({r["inspection_id"] for r in result["batches"]}) == 2
    assert len(author.hook_state["visual_source_inspections"]) == 2
    for batch, payload in zip(result["batches"], payloads):
        assert batch["source_sha256"] == render["pdf_sha256"].removeprefix("sha256:")
        for image, part in zip(batch["images"], payload["messages"][1]["content"][1:]):
            data = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
            assert hashlib.sha256(data).hexdigest() == image["png_sha256"]
            assert data == Path(image["image_path"]).read_bytes()


def test_source_edits_do_not_stop_reading_the_recorded_pdf_or_certify_new_source(document, monkeypatch):
    author, _, payloads = document
    actual_observe = w_visual._observe_visual_source

    async def change_after_first_batch(*args, **kwargs):
        result = await actual_observe(*args, **kwargs)
        path = author.project_worktree / "paper/manuscript/sections/results.tex"
        path.write_text(path.read_text() + "\nA legitimate later scientific revision.\n")
        return result

    monkeypatch.setattr(w_visual, "_observe_visual_source", change_after_first_batch)
    result = asyncio.run(w_visual._inspect_manuscript(author))
    assert result['status'] == 'success' and result['completed']
    assert result['recorded_subject_unchanged'] and result['whole_document_observed']
    assert result['pages_observed'] == list(range(1, 8)) and result['pages_unobserved'] == []
    assert result['render_binding_observation']['matches_working_revision_at_observation'] is False
    assert len(payloads) == 2
    exported = asyncio.run(_submit_manuscript(author))
    assert exported['status'] == 'error' and 'PDF/source identity mismatch' in exported['error']


def test_existing_pdf_is_readable_after_source_edit_without_recompile_or_repeated_parameters(document):
    author, render, payloads = document
    source = author.project_worktree / 'paper/manuscript/sections/results.tex'
    source.write_text(source.read_text() + '\nA new editable-source revision, not a newly rendered PDF.\n')
    original_pdf = Path(render['pdf_path']).read_bytes()
    result = asyncio.run(execute('inspect_manuscript', author, pages=[1]))

    assert result['status'] == 'success' and result['completed'], result
    assert result['recorded_subject']['source_revision'] == render['source_revision']
    assert result['render_binding_observation']['matches_working_revision_at_observation'] is False
    assert result['pages_observed'] == [1] and len(payloads) == 1
    assert Path(render['pdf_path']).read_bytes() == original_pdf
    assert 'new editable-source revision' in source.read_text()
    paired = asyncio.run(_submit_manuscript(author))
    assert paired['status'] == 'error', paired
    source_only = asyncio.run(_submit_manuscript(author, source_only=True))
    assert source_only['status'] == 'success' and source_only['pdf_path'] is None


def test_unavailable_visual_service_is_observation_not_an_export_gate(document, monkeypatch):
    author, _, payloads = document
    monkeypatch.setattr(model_roles, "_bindings", {})
    result = asyncio.run(w_visual._inspect_manuscript(author))
    assert not result["completed"] and not result["whole_document_observed"]
    assert result["pages_unobserved"] == list(range(1, 8)) and not payloads
    exported = asyncio.run(_submit_manuscript(author))
    assert exported["status"] == "success", exported
    assert exported["known_gaps"]


def test_native_reviewer_observes_its_frozen_pdf_after_working_pdf_changes(document):
    author, render, payloads = document
    snapshot = paper_dir(author) / "review_snapshots/actual-frozen.pdf"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    snapshot.write_bytes(Path(render["pdf_path"]).read_bytes())
    subject = author.save_artifact("manuscript", "visual_frozen_subject", "Actual frozen source fixture.",
        metadata={"deliverable": False, "pdf_path": str(snapshot), "pdf_sha256": render["pdf_sha256"],
                  "pages": 7, "source_revision": render["source_revision"]})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"]}
    Path(render["pdf_path"]).write_bytes(b"Later working PDF bytes are not the frozen subject.")
    result = asyncio.run(w_visual._inspect_manuscript(reviewer, pages=[3]))
    assert result["completed"] and result["pages_observed"] == [3]
    assert result["pages_unobserved"] == [1, 2, 4, 5, 6, 7]
    assert result["recorded_subject"]["artifact_id"] == subject["id"]
    assert result["batches"][0]["source_path"] == str(snapshot)
    assert len(payloads) == 1


def test_new_host_dispatch_cannot_borrow_old_visual_observation_with_same_provider_alias(document):
    author, render, payloads = document
    arguments = dict(path=render["pdf_path"], question="Read these actual page pixels", pages=[1])
    first = asyncio.run(visual_source._inspect_visual_source(author, **arguments))
    author._tool_dispatches["same-provider-alias"] = "different-host-visual-dispatch"
    assert asyncio.run(visual_source._recover_visual_inspection(arguments,
        state=author, tool_call_id="same-provider-alias")) is None
    second = asyncio.run(visual_source._inspect_visual_source(author, **arguments))
    assert first["inspection_id"] != second["inspection_id"] and len(payloads) == 2


def test_original_document_inspection_recovers_after_later_pdf_change_without_new_model_call(document):
    author, render, payloads = document
    result = asyncio.run(w_visual._inspect_manuscript(author, pages=[1, 7]))
    Path(render["pdf_path"]).write_bytes(b"Later legitimate PDF revision")
    recovered = asyncio.run(w_visual._recover_manuscript_inspection({"pages": [1, 7]},
        state=author, tool_call_id="same-provider-alias"))
    assert recovered == {"result": result}
    assert len(payloads) == 1
    assert recovered["result"]["recorded_subject"]["pdf_sha256"] == render["pdf_sha256"]


def test_actual_author_pixels_are_exported_without_requiring_another_peer_review(document):
    author, _, _ = document
    inspected = asyncio.run(w_visual._inspect_manuscript(author))
    exported = asyncio.run(_submit_manuscript(author))
    assert exported["status"] == "success", exported
    metadata = author.read_artifact(exported["artifact"]["id"])["metadata"]
    assert metadata["visual_review"] == "completed" and metadata["visual_pages_seen"] == list(range(1, 8))
    assert metadata["review_status"] == "unverified"
    assert metadata["visual_inspections"] == inspected["batches"]
    assert not any("Current PDF visual inspection is" in gap for gap in exported["known_gaps"])


def test_tampered_pixel_receipt_is_not_visual_coverage_and_does_not_block_export(document):
    author, _, _ = document
    inspected = asyncio.run(w_visual._inspect_manuscript(author))
    for batch in inspected["batches"]:
        Path(batch["images"][0]["image_path"]).write_bytes(b"Changed image after inspection")
    exported = asyncio.run(_submit_manuscript(author))
    assert exported["status"] == "success", exported
    metadata = author.read_artifact(exported["artifact"]["id"])["metadata"]
    assert metadata["visual_review"] == "unverified" and metadata["visual_pages_seen"] == []
    assert metadata["author_visual_receipt_errors"]


def test_unknown_conversion_owner_is_preserved_without_attempting_next_batch(document, monkeypatch):
    author, _, payloads = document
    calls = []

    async def unsettled(state, **kwargs):
        calls.append(kwargs)
        return {"status": "unknown", "outcome": "unknown", "completed": False,
            "do_not_resubmit": True, "safe_to_retry": False,
            "process_tree_receipt": {"owner": "original-conversion", "cleanup_confirmed": False}}

    monkeypatch.setattr(w_visual, "_observe_visual_source", unsettled)
    result = asyncio.run(w_visual._inspect_manuscript(author))
    assert result["status"] == "unknown" and result["do_not_resubmit"]
    assert result["process_tree_receipt"]["owner"] == "original-conversion"
    assert len(calls) == 1 and not payloads
    assert result["pages_observed"] == [] and result["pages_unobserved"] == list(range(1, 8))
    recovered = asyncio.run(w_visual._recover_manuscript_inspection({}, state=author,
        tool_call_id="same-provider-alias"))
    assert recovered == {"result": result} and len(calls) == 1


def test_core_recovers_original_all_page_result_after_lost_tool_result_and_later_revision(document, monkeypatch):
    from core import child_dispatch, tool_registry
    from core.agent_loop import run_loop, load_messages_checkpoint
    from core.conversation_store import dispatch_anchors, reconcile_reentrant_calls, unresolved_tool_calls
    from core.harness import NodeHarness
    from core.llm import LLMMessage, LLMResponse

    author, render, payloads = document
    actual_execute = tool_registry.execute
    outcomes = []

    class ProcessLoss(BaseException):
        pass

    class OneInspection:
        model = "scripted-no-network-author"

        async def chat(self, messages, **kwargs):
            return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
                "id": "all-final-pages", "type": "function", "function": {
                    "name": "inspect_manuscript", "arguments": "{}"}}])

    async def lose_result(name, state, **arguments):
        result = await actual_execute(name, state, **arguments)
        if name == "inspect_manuscript":
            assert result["completed"], result
            outcomes.append(result)
            raise ProcessLoss()
        return result

    monkeypatch.setattr(tool_registry, "execute", lose_result)
    harness = NodeHarness(node_type="writing", system_prompt="Lifecycle test only.",
        tools=["inspect_manuscript"], max_turns=2, post_run_flow="none", kb_query="_disable")
    with pytest.raises(ProcessLoss):
        asyncio.run(run_loop(harness, author, [LLMMessage(role="user", content="Inspect the actual final PDF.")], OneInspection()))
    assert len(payloads) == 2 and len(outcomes) == 1
    Path(render["pdf_path"]).write_bytes(b"A legitimate later PDF revision.")
    monkeypatch.setattr(model_roles, "_bindings", {})  # Saved outcome does not need a still-configured service.
    messages, _ = load_messages_checkpoint(author)
    author._tool_dispatches = dispatch_anchors(child_dispatch.checkpoint(author))
    author.hook_state["_current_turn"] = 1
    assert unresolved_tool_calls(messages) == {"all-final-pages": "inspect_manuscript"}
    asyncio.run(reconcile_reentrant_calls(author, messages, turn=1))
    assert not unresolved_tool_calls(messages)
    recovered = json.loads(next(m.content for m in messages if m.role == "tool"))
    assert recovered == outcomes[0]
    assert recovered["recorded_subject"]["pdf_sha256"] == render["pdf_sha256"]
    assert len(payloads) == 2  # No second paid inspection of either batch.


def test_working_context_marks_later_edits_distinct_from_recorded_visual_success(document):
    from types import SimpleNamespace
    from core.loop_hooks import HookContext
    from core.llm import framework_notice_body
    from nodes.writing.hooks import _current_working_context

    author, _, _ = document
    result = asyncio.run(w_visual._inspect_manuscript(author, pages=[1]))
    assert result["recorded_subject_unchanged"]
    path = author.project_worktree / "paper/manuscript/sections/results.tex"
    path.write_text(path.read_text() + "\nA legitimate later revision.\n")
    message = _current_working_context(HookContext(SimpleNamespace(), author, [], 2))
    snapshot = json.loads(framework_notice_body(message).partition("\n")[2])
    assert snapshot["final_visual_navigation"]["recorded_subject_unchanged"] is True
    assert snapshot["final_visual_navigation"]["matches_current_working_revision"] is False


def test_current_printed_arithmetic_and_layout_reach_author_before_layout_stage(tmp_path):
    from types import SimpleNamespace
    from core.loop_hooks import HookContext
    from nodes.writing.hooks import _current_working_context
    from nodes.writing.tests.test_author_delivery import _rendered
    from nodes.writing.tests.test_w_rebuild import _state
    from nodes.writing.tools.w_common import paper_dir, write_json

    author = _state(tmp_path)
    report = _rendered(author)
    report["layout_audit"] = {"hard_failures": [{"category": "overfull_hbox", "overflow_pt": 199}]}
    report["printed_arithmetic"] = {"findings": [{"page": 3, "expression": "4/8 = 25%"}]}
    report["printed_outcome_count_questions"] = [{"outcome": "fail", "total": 28, "unit": "samples",
        "passages": [{"page": 1, "count": 7}, {"page": 2, "count": 5}]}]
    report["table_threshold_questions"] = [{"tex": "results.tex", "label": "tab:latency", "row": "east",
        "heading": "samples passing latency ≤ 3.00", "range": "1.00--2.00", "reported": "0/7", "implied": "7/7"}]
    report["printed_workflow_passages"] = [{"page": 2, "passage": "the private dispatch ledger"}]
    write_json(author, paper_dir(author) / "render_report.json", report)
    from nodes.writing.tools.w_deliver import _submit_manuscript
    exported = asyncio.run(_submit_manuscript(author, quality_status="draft"))
    assert exported["status"] == "success"
    gaps = "\n".join(exported["known_gaps"])
    assert "page 3" in gaps and "4/8 = 25%" in gaps
    assert "page 2" in gaps and "the private dispatch ledger" in gaps
    assert "page 1 reports 7, page 2 reports 5" in gaps
    assert "tab:latency, row east" in gaps and "implies 7/7" in gaps
    context = HookContext(SimpleNamespace(), author, [], 1)
    message = _current_working_context(context)
    assert "4/8 = 25%" in message.content and "overfull_hbox" in message.content
    assert "cross_page_outcome_counts" in message.content
    assert "range_and_threshold_counts" in message.content
    (paper_dir(author) / "pages.txt").write_text("altered")
    assert "current_findings" not in _current_working_context(context).content


def test_printed_workflow_hints_keep_legitimate_data_formats_and_method_terms(tmp_path):
    from nodes.writing.tools.w_render import printed_workflow_observations
    findings = printed_workflow_observations([
        "The study tests a ledger. We share anonymized trajectories in runs.json.",
        "The regression uses leave-one-out validation.\n\nOur artifact is in .research/runtime/runs/abc/output.json.",
        "Detailed counts were stored in trial_dispatch_log.json.",
        "The framework reconciled different worktrees before writing the ledger.",
        "We compare execution across worktrees.\n\nThe evaluation framework measures memory."])
    assert [finding["page"] for finding in findings] == [2, 3, 4]

def test_reuse_actual_source_panel_preserves_pixels_and_existing_author_file(tmp_path):
    import io
    from PIL import Image
    from nodes.writing.tools.w_common import manuscript_dir

    state = _bound_author(tmp_path)
    source = state.project_worktree / "visible-source.png"
    source.parent.mkdir(parents=True, exist_ok=True)
    art = Image.new("RGB", (100, 60), "blue")
    art.paste("red", (50, 0, 100, 60))
    art.save(source)
    arguments = {"path": str(source), "crop": [0.5, 0, 1, 1]}
    copied = asyncio.run(execute("copy_source_figure", state, **arguments))
    assert copied["status"] == "success", copied
    target = manuscript_dir(state) / copied["project_path"]
    with Image.open(io.BytesIO(target.read_bytes())) as crop:
        assert crop.size == (50, 60) and crop.getpixel((0, 30)) == (255, 0, 0)
    assert copied["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert copied["png_sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
    again = asyncio.run(execute("copy_source_figure", state, **arguments))
    assert again["project_path"] == copied["project_path"]
    target.write_bytes(b"existing author edit")
    assert asyncio.run(execute("copy_source_figure", state, **arguments))["status"] == "error"
    assert target.read_bytes() == b"existing author edit"

def test_final_pdf_reports_the_missing_column_even_when_page_pixels_cannot_show_it(tmp_path):
    fitz = pytest.importorskip("fitz")
    from nodes.writing.tools.w_render import pdf_page_boundary_text

    pdf = tmp_path / "cropped.pdf"
    with fitz.open() as doc:
        normal = doc.new_page(width=400, height=400)
        normal.insert_text((25, 50), "Visible prose")
        cropped = doc.new_page(width=400, height=400)
        cropped.insert_text((25, 50), "Visible header")
        cropped.insert_text((280, 50), "Outcome")
        cropped.set_cropbox(fitz.Rect(0, 0, 200, 400))
        doc.save(pdf)
    result = pdf_page_boundary_text(pdf)
    assert result["pages_examined"] == [1, 2]
    assert [(item["page"], item["sample"]) for item in result["findings"]] == [(2, "Outcome")]


def test_printed_status_labels_and_split_record_names_stay_locatable():
    from nodes.writing.tools.w_render import printed_workflow_observations
    findings = printed_workflow_observations([
        "We report 5 VERIFIABLE, 3 PARTIAL records from the dispatcher.",
        "Reconciliation appears in ledger audit\n12 conditions.json.",
        "The study analyses 4 partial responses. Its public dataset is data.json."])
    assert [row["page"] for row in findings] == [1, 2]
def test_explicit_final_inspection_resumes_only_unseen_pages(document):
    author, _, payloads = document
    assert author.node_type == "writing"
    asyncio.run(w_visual._inspect_manuscript(author, pages=[1, 3, 5, 7]))
    delivery = asyncio.run(execute("submit_manuscript", author))
    assert delivery["status"] == "success", delivery
    final = delivery["final_page_observations"]
    assert final["pages_seen"] == list(range(1, 8)), final
    assert [row["page"] for row in final["findings"]] == [2, 4, 6]
    assert len(payloads) == 4
    again = asyncio.run(w_visual.inspect_remaining_pages(author))
    assert again["pages_missing"] == [] and len(payloads) == 4


def test_a_focused_page_question_does_not_fan_an_exhausted_budget_out_across_the_document(document, monkeypatch):
    author, _, payloads = document
    monkeypatch.setattr(w_visual, "_revision_reading", lambda state: {"prompt": "Adjudicate an unrelated confidence interval."})
    original = LLMClient._post_with_retry

    async def exhaust(self, payload, **kwargs):
        response = await original(self, payload, **kwargs)
        response["choices"][0].update(finish_reason="length", message={"role": "assistant", "content": ""})
        return response

    monkeypatch.setattr(LLMClient, "_post_with_retry", exhaust)
    result = asyncio.run(w_visual._inspect_manuscript(author, question="Read the axis label."))
    assert result["pages_observed"] == [] and result["pages_unobserved"] == list(range(1, 8))
    assert [b["invocation_identity"]["batch_pages"] for b in result["batches"]] == [[1, 2, 3, 4], [5, 6, 7], [1], [5]]
    assert all("Read the axis label." in b["question"] and "unrelated confidence interval" not in b["question"]
               for b in result["batches"])
    assert len(payloads) == 4


def test_truncated_full_page_is_separate_from_its_scientific_question_and_other_pages(document, monkeypatch):
    author, _, payloads = document
    actual = LLMClient._post_with_retry
    reading = {"context_id": "issue-change", "prompt": "Read a disputed scientific quantity.",
               "revisions": [{"issue": "disputed"}]}
    monkeypatch.setattr(w_visual, "_revision_reading", lambda state: reading)

    async def limited(self, payload, **kwargs):
        response = await actual(self, payload, **kwargs)
        prompt = payload["messages"][1]["content"][0]["text"]
        if '"page": 4' in prompt and reading["prompt"] in prompt:
            response["choices"][0].update(finish_reason="length", message={"role":"assistant", "content":""})
        return response

    monkeypatch.setattr(LLMClient, "_post_with_retry", limited)
    inspection = asyncio.run(w_visual._inspect_manuscript(author))
    assert inspection["pages_observed"] == [1, 2, 3, 5, 6, 7] and not inspection["completed"]
    delivery = asyncio.run(execute("submit_manuscript", author))
    final = delivery["final_page_observations"]
    assert delivery["status"] == "success" and final["pages_seen"] == list(range(1, 8))
    assert final["revision_reading"]["pages_without_that_question"] == [4]
    assert any("Page 4" in error for error in final["errors"])
    calls = len(payloads)
    again = asyncio.run(w_visual.inspect_remaining_pages(author))
    assert again["revision_reading"] == final["revision_reading"] and len(payloads) == calls


def test_interrupted_submit_reconciles_visual_read_and_exports_other_pages(document, monkeypatch):
    from core import child_dispatch
    from core.agent_loop import run_loop, load_messages_checkpoint
    from core.conversation_store import dispatch_anchors, reconcile_reentrant_calls, unresolved_tool_calls
    from core.harness import NodeHarness
    from core.llm import LLMMessage, LLMResponse

    author, render, payloads = document
    class LostProcess(BaseException):
        pass

    class OneSubmission:
        model = "fixture-author"
        async def chat(self, messages, **kwargs):
            return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
                "id": "submit-draft", "type": "function", "function": {
                    "name": "submit_manuscript", "arguments": "{}"}}])

    original = LLMClient._post_with_retry
    async def lost_visual_response(self, payload, **kwargs):
        response = await original(self, payload, **kwargs)
        if len(payloads) == 2:
            raise LostProcess()
        return response

    monkeypatch.setattr(LLMClient, "_post_with_retry", lost_visual_response)
    harness = NodeHarness(node_type="writing", system_prompt="Submit the paper.", tools=["submit_manuscript"],
                          max_turns=2, post_run_flow="none", kb_query="_disable")
    with pytest.raises(LostProcess):
        asyncio.run(run_loop(harness, author, [LLMMessage(role="user", content="Submit.")], OneSubmission()))
    messages, _ = load_messages_checkpoint(author)
    author._tool_dispatches = dispatch_anchors(child_dispatch.checkpoint(author))
    assert unresolved_tool_calls(messages) == {"submit-draft": "submit_manuscript"}
    assert w_visual.recover_interrupted_submission({"source_only": True}, state=author, tool_call_id="submit-draft") is None
    asyncio.run(reconcile_reentrant_calls(author, messages, turn=1))
    assert not unresolved_tool_calls(messages)
    recovered = json.loads(next(m.content for m in messages if m.role == "tool"))
    assert recovered["registration_status"] == "interrupted_before_registration"
    assert recovered["unconfirmed_visual_pages"] == [2] and recovered["pdf_sha256"] == render["pdf_sha256"]
    assert len(payloads) == 2
    author.hook_state.pop("_current_tool_call_id_being_executed", None)
    result = asyncio.run(execute("submit_manuscript", author))
    assert result["status"] == "success", result
    assert result["final_page_observations"]["pages_missing"] == [2]
    assert result["final_page_observations"]["pages_seen"] == [1, 3, 4, 5, 6, 7]
    assert len(payloads) == 7
    assert Path(result["pdf_path"]).read_bytes() == Path(render["pdf_path"]).read_bytes()


def test_recover_registered_submit_uses_exact_dispatch_and_frozen_bytes(document):
    from nodes.writing.tools.w_deliver import _recover_submission
    author, render, payloads = document
    args = {"reason": "Original submission."}
    delivered = asyncio.run(execute("submit_manuscript", author, **args))
    assert delivered["status"] == "success"
    call = author.hook_state["_current_tool_call_id_being_executed"]
    recovered = _recover_submission(args, state=author, tool_call_id=call)["result"]
    assert recovered["pdf_sha256"] == render["pdf_sha256"] and recovered["visual_pages_seen"] == list(range(1, 8))
    assert recovered["artifact"]["version"] == delivered["artifact"]["version"]
    assert _recover_submission({}, state=author, tool_call_id=call) is None
    Path(delivered["pdf_path"]).write_bytes(b"changed archived PDF")
    assert _recover_submission(args, state=author, tool_call_id=call) is None
    assert len(payloads) == 7


def test_correction_reaches_the_actual_pdf_including_text_after_a_graphics_page(document):
    pymupdf = pytest.importorskip("pymupdf")
    from core.research_workspace import remember
    from nodes.writing.tools import w_render

    author, render, payloads = document
    pdf = Path(render["pdf_path"])
    with pymupdf.open() as doc:
        doc.new_page().insert_text((40, 80), "Abstract: constant density")
        figure = doc.new_page()
        figure.draw_rect((40, 40, 100, 70), fill=(0.1, 0.3, 0.4))
        doc.new_page().insert_text((40, 80), "Legend: constant density")
        pdf.write_bytes(doc.tobytes())
    # Before the extraction fix, a graphics-only page was missing in stored text.
    (paper_dir(author) / "pages.txt").write_text("Abstract: constant density\fLegend: constant density")
    render.update(pages=2, **capture_render_binding(author, pdf))
    write_json(author, paper_dir(author) / "render_report.json", render)
    page_text = w_render._pdf_pages(pdf)
    assert len(page_text) == 3 and not page_text[1].strip()
    initial = asyncio.run(execute("inspect_manuscript", author, pages=[1]))
    assert initial["recorded_subject"]["pages"] == 3
    remember(author, key="material", kind="issue", text="The interval changed during measurement")
    response = asyncio.run(execute("address_research_issue", author, issue_key="material",
        reasoning='Recalculation rules out “constant density” at both endpoints.',
        disposition="corrected"))
    assert response["status"] == "success", response
    printed = response["printed_wording"]
    assert printed["pdf_sha256"] == render["pdf_sha256"]
    assert printed["pages_searched"] == [1, 2, 3]
    assert [m["page"] for m in printed["matches"]] == [1, 3]
    final = asyncio.run(w_visual.inspect_remaining_pages(author))
    assert final["pages_seen"] == [1, 2, 3]
    assert final["revision_reading"]["pages_prompted_about_these_corrections"] == [1, 2, 3]
    assert final["revision_reading"]["pages_without_that_question"] == []
    wire_text = [p["messages"][1]["content"][0]["text"] for p in payloads]
    assert "Recalculation rules out" not in wire_text[0]
    assert all("Recalculation rules out" in message for message in wire_text[1:])
    remember(author, key="unrelated", kind="question", text="Separate method question")
    assert asyncio.run(w_visual.inspect_remaining_pages(author))["revision_reading"] == final["revision_reading"]
    assert len(payloads) == 4
    # Outdated wording in a cached text file cannot create a printed match.
    (paper_dir(author) / "pages.txt").write_text("never printed here\f\fnever printed here")
    render.update(**capture_render_binding(author, pdf))
    write_json(author, paper_dir(author) / "render_report.json", render)
    absent = asyncio.run(w_render._read_pages(author, phrases=["never printed here"]))
    assert absent["status"] == "success" and absent["matches"] == []


def test_reviewer_reads_text_from_the_original_assigned_pdf(document):
    pymupdf = pytest.importorskip("pymupdf")
    from core.research_workspace import remember, address_issue
    from nodes.writing.tools import w_render

    author, render, _ = document
    snapshot = paper_dir(author) / "frozen-for-reader.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_text((40, 80), "Original measured interval")
        snapshot.write_bytes(doc.tobytes())
    digest = "sha256:" + hashlib.sha256(snapshot.read_bytes()).hexdigest()
    subject = author.save_artifact("manuscript", "read_original", "Actual assigned original",
        metadata={"deliverable": False, "pdf_path": str(snapshot), "pdf_sha256": digest, "pages": 1,
                  "source_revision": render["source_revision"]})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"artifact_id": subject["id"]}
    remember(author, key="current", kind="issue", text="Later objection")
    address_issue(author, issue_key="current", reasoning="Later private author decision", disposition="corrected")
    assert w_visual._revision_reading(reviewer) == {}
    pages = asyncio.run(w_render._read_pages(reviewer, phrases=["measured interval"]))
    assert pages["n_pages"] == 1 and pages["matches"][0]["page"] == 1
    assert pages["pdf_sha256"] == digest


def test_analyst_can_examine_actual_current_print_and_original_pixels(document):
    from core.loader import load_harness
    from core.state import State

    author, render, payloads = document
    analyst = State.new("analysis", author.root.parent, project_id=author.project_id,
                        session_id=author.session_id, project_worktree=author.project_worktree)
    assert {"read_pages", "inspect_manuscript", "inspect_visual_source"} <= set(load_harness("analysis").tools)
    page = asyncio.run(execute("read_pages", analyst, pages=[2]))
    assert page["status"] == "success" and page["pdf_sha256"] == render["pdf_sha256"]
    assert page["n_pages"] == 7 and "Actual page2" not in page["text"]
    view = asyncio.run(execute("inspect_manuscript", analyst, pages=[2], question="Read the vertical axis."))
    assert view["completed"] and view["pages_observed"] == [2]
    assert view["recorded_subject"]["pdf_sha256"] == page["pdf_sha256"]
    assert not w_visual.verified_author_visuals(author, render)[0]
    assert render["pdf_sha256"].endswith(view["batches"][0]["source_sha256"])
    crop = asyncio.run(execute("inspect_visual_source", analyst, path=page["pdf_path"], pages=[2],
                               crop=[0, 0, 0.5, 1], question="Read the original marks."))
    assert crop["completed"] and crop["source_sha256"] == view["batches"][0]["source_sha256"]
    assert len(payloads) == 2
    Path(render["pdf_path"]).write_bytes(b"changed after consultation")
    again = asyncio.run(execute("read_pages", analyst, pages=[2]))
    assert again["status"] == "error" and "text" not in again


def test_printed_editorial_placeholders_are_located_without_guessing_declarations():
    from nodes.writing.tools.w_render import printed_editorial_placeholders
    pages = ["The model handles placeholder tokens [12].", "Disclosures\n[Funding placeholder: to be\ncompleted by the authors.] [13]"]
    assert printed_editorial_placeholders(pages) == [{"page": 2, "text": "[Funding placeholder: to be completed by the authors.]"}]
