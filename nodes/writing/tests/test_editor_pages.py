"""Temporary PDF, geometry and saved-receipt tests. No external model calls."""

import asyncio
import ctypes
import json
from pathlib import Path

import pypdfium2 as pdfium
import pytest
from PIL import Image
from pypdfium2 import raw

from nodes.writing import editor_pages, visual_work
from nodes.writing.tests.test_claim_context import _state
from nodes.writing.tests.test_final_visual_document import document  # noqa: F401
from nodes.writing.tools.w_common import paper_dir
from nodes.writing.tools.w_deliver import capture_render_binding


def _render(tmp_path, count=1):
    state, paper, manuscript = _state(tmp_path)
    pdf = paper / "manuscript.pdf"
    with pdfium.PdfDocument.new() as doc:
        for _ in range(count):
            page = doc.new_page(240, 320)
            for text, x, y, pt in [
                ("Figure 1. Dose", 8, 288, 10),
                ("Table 2. Yield", 8, 250, 10),
                ("Group A   0.31", 8, 220, 6),
                ("Last words", 220, 170, 10),
            ]:
                obj = raw.FPDFPageObj_NewTextObj(doc, b"Helvetica", pt)
                assert raw.FPDFText_SetText(
                    obj, (ctypes.c_ushort * (len(text) + 1))(*map(ord, text))
                )
                raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, x, y)
                raw.FPDFPage_InsertObject(page, obj)
            image = pdfium.PdfImage.new(doc)
            image.set_bitmap(pdfium.PdfBitmap.from_pil(Image.new("RGB", (20, 20))))
            image.set_matrix(pdfium.PdfMatrix(80, 0, 0, 80, 180, 30))
            page.insert_obj(image)
            page.gen_content()
            page.close()
        doc.save(str(pdf))
    (paper / "pages.txt").write_text("\f".join(["Figure 1. Dose"] * count))
    render = {
        "status": "success",
        "pdf_path": str(pdf),
        "pages": count,
        "overfull_hboxes": 3,
        "author_notes": "private memo",
        "layout_audit": {
            "hard_failures": [
                {"category": "overfull_alignment", "overflow_pt": 21, "context": "private memo"}
            ]
        },
        "hard_lines": {
            "H7_layout": {"overfull_gt15pt": 1, "locations": ["21pt @ lines 10--12"]},
            "H9_figure_legibility": {
                "figures": [{"page": 1, "median_text_pt": 6, "measured": True}]
            },
            "H12_print_size": {"pages": [{"page": 1, "words_below_7pt": 9, "min_pt": 5.8}]},
        },
        "page_boundary_text": {
            "findings": [{"page": 1, "outside_characters": 4, "sample": "private memo"}]
        },
        **capture_render_binding(state, pdf),
    }
    (paper / "render_report.json").write_text(json.dumps(render))
    return state, render, manuscript


def test_page_geometry_caption_candidates_and_compiler_findings_are_separate(tmp_path):
    state, render, _ = _render(tmp_path)
    packet = editor_pages.capture(state)
    assert packet["status"] == "current"
    assert packet["pdf_sha256"] == render["pdf_sha256"]
    assert packet["visual"]["status"] == "unverified"
    (page,) = packet["page_samples"]
    assert page["text_size_pt"] == {"min": 6, "median": 10}
    assert [x["kind"] for x in page["caption_candidates"]] == ["figure", "table"]
    assert "Group A" in page["caption_candidates"][1]["excerpt"]
    assert page["outside_counts"] == {"text": 1, "image": 1, "form": 0}
    layout = packet["layout"]
    assert layout["overfull_hboxes"] == 3 and layout["overfull_gt15pt"] == 1
    assert layout["layout_audit"][0]["overflow_pt"] == 21
    assert layout["small_word_boxes"][0]["min_pt"] == 5.8
    assert layout["figure_labels"][0]["median_text_pt"] == 6
    assert layout["text_outside_page"][0]["outside_characters"] == 4
    assert "private memo" not in json.dumps(packet) and str(tmp_path) not in json.dumps(packet)


@pytest.mark.parametrize(
    "file", ["manuscript.pdf", "pages.txt", "manuscript/main.tex", "render_report.json"]
)
def test_missing_or_stale_output_does_not_expose_old_pages(tmp_path, file):
    state, _, _ = _render(tmp_path)
    (paper_dir(state) / file).write_text("changed")
    packet = editor_pages.capture(state)
    assert packet["status"] == "source_only" and not packet["page_samples"]
    assert packet["visual"]["status"] == "unverified"


def test_redirected_output_refused_before_freshness_reads_pdf(tmp_path, monkeypatch):
    state, render, _ = _render(tmp_path)
    paper = paper_dir(state)
    outside = tmp_path / "other.pdf"
    Path(render["pdf_path"]).rename(outside)
    (paper / "manuscript.pdf").symlink_to(outside)
    monkeypatch.setattr(
        editor_pages, "render_freshness", lambda *a: pytest.fail("followed redirect")
    )
    assert editor_pages.capture(state)["status"] == "source_only"
    (paper / "manuscript.pdf").unlink()
    (paper / "manuscript.pdf").write_bytes(b"new")
    render["pdf_path"] = str(outside)
    (paper / "render_report.json").write_text(json.dumps(render))
    assert editor_pages.capture(state)["status"] == "source_only"


def test_long_document_sampling_is_bounded(tmp_path):
    state, _, _ = _render(tmp_path, 45)
    packet = editor_pages.capture(state)
    assert packet["truncated"] and packet["pages"] == 45
    assert packet["page_samples"][-1]["page"] == 45
    assert len(json.dumps(packet, ensure_ascii=False)) <= 18000


def test_full_partial_and_mismatched_visual_receipts(document):  # noqa: F811
    state, _, payloads = document
    state.hook_state.pop("_current_tool_call_id_being_executed", None)
    report = asyncio.run(visual_work.inspect_final_document(state, "editor_fixture"))
    report["observations"] = ["private memo"]
    packet = editor_pages.capture(state, visual=report)
    visual = packet["visual"]
    assert visual["status"] == "observed" and visual["pages_observed"] == list(range(1, 8))
    first = report["batches"][0]
    assert visual["observations"][0] == {"pages": [1, 2], "observation": first["observations"]}
    assert "private memo" not in json.dumps(packet)
    Path(first["images"][0]["image_path"]).write_bytes(b"corrupt")
    partial = editor_pages.capture(state)["visual"]
    assert partial["status"] == "partial" and partial["pages_observed"] == [3, 4, 5, 6, 7]
    mismatch = {**report, "recorded_subject": {**report["recorded_subject"], "pdf_sha256": "wrong"}}
    assert editor_pages.capture(state, visual=mismatch)["visual"]["status"] == "unverified"
    assert len(payloads) == 4


def test_no_pdf_or_unreadable_visual_report_does_not_claim_pixels(tmp_path):
    state, paper, _ = _state(tmp_path)
    packet = editor_pages.capture(state)
    assert packet["status"] == "source_only" and packet["visual"]["status"] == "unverified"
    assert not (paper / "manuscript.pdf").exists()


def test_source_change_during_read_discards_page_proof(tmp_path, monkeypatch):
    state, _, manuscript = _render(tmp_path)
    extract = editor_pages._page

    def extract_and_change_source(page, number):
        result = extract(page, number)
        (manuscript / "main.tex").write_text("new article")
        return result

    monkeypatch.setattr(editor_pages, "_page", extract_and_change_source)
    assert editor_pages.capture(state)["status"] == "source_only"
