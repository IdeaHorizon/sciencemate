"""Bounded page evidence for Editor, without rendering or requesting a visual review."""

from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import closing
from pathlib import Path
from statistics import median
from types import SimpleNamespace

import pypdfium2 as pdfium
from pypdfium2 import raw

from core.secrets import redact

from .editor_materials import _safe_name
from .tools import w_visual
from .tools.w_claims import _resolve_source
from .tools.w_common import paper_dir, render_dir, worktree_root
from .tools.w_deliver import render_freshness

_LIMIT = 18_000
_CAPTION = re.compile(
    r"^\s*(fig(?:ure)?\.?|table|图|表)\s*(?:[SA]?\d+|[IVX]+\b|[一二三四五六七八九十]+)", re.I
)
_UNSEEN = "No verified page pixels. Clipping and legibility are unverified."


def _unseen():
    return {"status": "unverified", "pages_observed": [], "observations": [], "note": _UNSEEN}


def _source_only(reason):
    return {
        "status": "source_only",
        "reason": reason,
        "page_samples": [],
        "layout": {},
        "visual": _unseen(),
        "limitations": "Use the supplied source only. No current PDF layout verified.",
    }


def _size(item):
    return len(json.dumps(item, ensure_ascii=False, allow_nan=False))


def _visual(state, render, report):
    if report is None:
        report = state.hook_state.get("writing_visual_inspection") or {}
    subject = report.get("recorded_subject") or {}
    if report.get("recorded_subject_unchanged") is not True or any(
        subject.get(k) != render[k] for k in ("pdf_sha256", "pages", "source_revision")
    ):
        return _unseen()

    # Scope verification to existing receipts of this exact file and operation.
    # No prompts, questions, reviews, paths, provider errors or raw report text.
    ids = {batch.get("inspection_id") for batch in report.get("batches") or []}
    receipts = Path(state.root).resolve() / "visual_inspections"
    if receipts.resolve() != receipts:
        return _unseen()
    candidates = [
        row
        for row in state.hook_state.get("visual_source_inspections") or []
        if row.get("source_path") == render["pdf_path"] and row.get("inspection_id") in ids
    ]
    run = SimpleNamespace(root=state.root, hook_state={"visual_source_inspections": candidates})
    rows, _ = w_visual.verified_author_visuals(run, render)
    observed = set()
    snippets = []
    for row in rows:
        text = row.get("observations")
        images = row["images"]
        pages = [img.get("page") for img in images]
        if (
            not isinstance(text, str)
            or not text.strip()
            or any(img.get("crop") is not None for img in images)
            or not all(
                type(p) is int and 1 <= p <= render["pages"] and p in report["pages_observed"]
                for p in pages
            )
        ):
            continue
        observed.update(pages)
        snippets.append((pages, redact(text)))
    if not snippets or len(observed) > 400:
        return _unseen()
    take = max(80, min(2000, 4800 // len(snippets)))
    result = {
        "status": "observed" if len(observed) == render["pages"] else "partial",
        "pages_observed": sorted(observed),
        "observations": [],
        "truncated": False,
        "note": "Prior observations. Pixels on unlisted pages are unverified.",
    }
    for pages, text in snippets:
        result["observations"].append({"pages": pages, "observation": text[:take]})
        if _size(result) > 6800:
            result["observations"].pop()
            result["truncated"] = True
            break
        result["truncated"] |= len(text) > take
    return result


def _numbers(row, keys):
    return {
        key: row[key]
        for key in keys.split()
        if type(row.get(key)) in (float, int) and math.isfinite(row[key]) and abs(row[key]) < 1e9
    }


def _layout(render):
    # Project only machine diagnostics. The original report can contain notes,
    # the brief, manuscript history, full filesystem paths and scientific advice.
    hard = render.get("hard_lines") or {}
    boxes = hard.get("H7_layout") or {}
    audit = render.get("layout_audit") or {}
    result = {
        **_numbers(render, "overfull_hboxes"),
        **_numbers(boxes, "overfull_gt15pt worst_pt"),
        **_numbers(audit, "warning_count hard_failure_count max_overflow_pt"),
    }
    for key in ("locations", "floats_too_large"):
        result[key] = [
            s
            for s in boxes.get(key, [])[:6]
            if isinstance(s, str) and re.fullmatch(r"[\d.]{1,15}pt @ lines? [0-9-]{1,20}", s)
        ]
    result["layout_audit"] = [
        {"category": x["category"], **_numbers(x, "overflow_pt")}
        for x in audit.get("hard_failures", [])[:8]
        if x.get("category")
        in {
            "overfull_hbox",
            "overfull_vbox",
            "overfull_alignment",
            "float_too_large_for_page",
            "tabularx_table_too_wide",
            "undefined_references",
            "undefined_citations",
        }
    ]
    result["text_outside_page"] = [
        _numbers(x, "page outside_characters")
        for x in (render.get("page_boundary_text") or {}).get("findings", [])[:10]
    ]
    result["small_word_boxes"] = [
        _numbers(x, "page words_below_7pt min_pt")
        for x in (hard.get("H12_print_size") or {}).get("pages", [])[:10]
    ]
    figures = (hard.get("H9_figure_legibility") or {}).get("figures", [])
    result["figure_labels"] = [
        _numbers(x, "page median_text_pt p10_text_pt") for x in figures if x.get("measured") is True
    ][:10]
    result["unmeasured_figures"] = sum(1 for x in figures if x.get("measured") is False)
    result["figure_questions"] = []
    for issue in (hard.get("H11_figure_files_match_outline") or {}).get("issues", [])[:8]:
        kind = (
            "compare figure with outline"
            if "included" in issue
            else ("check repeated artwork" if "file" in issue else "check figure label")
        )
        name = issue.get("label") or issue.get("file") or issue.get("part") or ""
        result["figure_questions"].append(
            {"check": kind, "location": name if re.fullmatch(r"[\w:.-]{1,64}", name) else ""}
        )
    return result


def _page(page, number):
    box = [round(x, 2) for x in page.get_bbox()]
    left, bottom, right, top = box
    with closing(page.get_textpage()) as text_page:
        if text_page.count_chars() > 80_000:
            return {"page": number, "page_box_pt": box, "truncated": True}
        lines = redact(text_page.get_text_bounded()).splitlines()
    excerpt = "\n".join(line.strip() for line in lines if line.strip())
    captions = []
    for i, line in enumerate(lines):
        if match := _CAPTION.match(line):
            table = match[1].lower() in {"table", "表"}
            captions.append(
                {
                    "kind": "table" if table else "figure",
                    "excerpt": "\n".join(lines[i : i + (4 if table else 2)])[:220],
                }
            )
    result = {
        "page": number,
        "page_box_pt": box,
        "excerpt": excerpt[:340],
        "caption_candidates": captions[:4],
        "text_objects": 0,
        "artwork_objects": 0,
        "outside_counts": {"text": 0, "image": 0, "form": 0},
        "boxes": [],
        "truncated": len(captions) > 4 or len(excerpt) > 340,
    }
    sizes = []
    kinds = {
        raw.FPDF_PAGEOBJ_IMAGE: "image",
        raw.FPDF_PAGEOBJ_FORM: "form",
        raw.FPDF_PAGEOBJ_TEXT: "text",
    }
    for i, obj in enumerate(page.get_objects(max_depth=1)):
        if i >= 5000:
            result["truncated"] = True
            break
        if obj.type not in kinds:
            continue
        kind = kinds[obj.type]
        bounds = [round(x, 2) for x in obj.get_bounds()]
        x0, y0, x1, y1 = bounds
        outside = x0 < left - 1 or y0 < bottom - 1 or x1 > right + 1 or y1 > top + 1
        if outside:
            result["outside_counts"][kind] += 1
        if kind == "text":
            result["text_objects"] += 1
            m = obj.get_matrix()
            pt = obj.get_font_size() * math.hypot(m.c, m.d)
            if math.isfinite(pt) and pt > 0:
                sizes.append(pt)
        else:
            result["artwork_objects"] += 1
        if (outside or kind != "text" or result["text_objects"] == 1) and len(result["boxes"]) < 5:
            result["boxes"].append({"kind": kind, "bounds_pt": bounds, "extends_outside": outside})
    if sizes:
        result["text_size_pt"] = {"min": round(min(sizes), 2), "median": round(median(sizes), 2)}
    return result


def _sample_order(count, layout):
    # Preserve both ends of the article and pages with measured concerns even
    # when a long document cannot fit into the editor's context.
    priority = [1, count]
    for key in ("text_outside_page", "small_word_boxes", "figure_labels"):
        for row in layout[key]:
            p = row.get("page")
            if type(p) is int and 1 <= p <= count:
                priority.append(p)
    return list(dict.fromkeys([*priority, *range(2, min(count, 40) + 1)]))[:40]


def capture(state, *, visual=None) -> dict:
    """Read only the current Writing output and matching saved full-page receipts."""
    try:
        root = worktree_root(state)
        if state.node_type != "writing" or not root or render_dir(state) != paper_dir(state):
            return _source_only("No editable Writing render location.")
        directory = paper_dir(state)
        report = directory / "render_report.json"
        pdf = directory / "manuscript.pdf"
        for path in (report, pdf, directory / "pages.txt"):
            _safe_name(root.resolve(), path)
            if _resolve_source(state, str(path)) != path or path.stat().st_nlink != 1:
                return _source_only("Unverified output location.")
        render = json.loads(report.read_text(encoding="utf-8"))
        if (
            render.get("pdf_path") != str(pdf)
            or type(render.get("pages")) is not int
            or render["pages"] <= 0
            or render_freshness(state, render)
        ):
            return _source_only("Render is incomplete, stale or outside this manuscript.")
        data = pdf.read_bytes()
        if "sha256:" + hashlib.sha256(data).hexdigest() != render["pdf_sha256"]:
            return _source_only("PDF changed during capture.")
        try:
            observations = _visual(state, render, visual)
        except (AttributeError, KeyError, ValueError, TypeError, OSError):
            observations = _unseen()
        count = render["pages"]
        result = {
            "status": "current",
            "pdf_sha256": render["pdf_sha256"],
            "source_revision": render["source_revision"],
            "pages": count,
            "layout": redact(_layout(render)),
            "visual": observations,
            "page_samples": [],
            "truncated": observations.get("truncated", False),
            "limitations": (
                "Extracted text can reorder columns. Caption candidates, word-box heights and "
                "outline discrepancies need confirmation. Top-level PDF object bounds in points "
                "may include intentionally cropped artwork. Forms need not be figures. Text sizes "
                "exclude embedded forms. Confirm clipping and legibility using actual pixels."
            ),
        }
        with pdfium.PdfDocument(data) as doc:
            if len(doc) != count or _size(result) > _LIMIT:
                return _source_only("Page count or render metadata could not be verified.")
            for number in _sample_order(count, result["layout"]):
                with closing(doc[number - 1]) as page:
                    sample = _page(page, number)
                result["page_samples"].append(sample)
                if _size(result) > _LIMIT:
                    result["page_samples"].pop()
                    break
                result["truncated"] |= sample.get("truncated", False)
        result["page_samples"].sort(key=lambda s: s["page"])
        result["truncated"] |= len(result["page_samples"]) < count
        if render_freshness(state, render):
            return _source_only("Source or render changed during capture.")
        return result
    except (
        OSError,
        ValueError,
        AttributeError,
        KeyError,
        TypeError,
        OverflowError,
        pdfium.PdfiumError,
    ):
        return _source_only("No readable, verified current PDF and render report.")
