"""Read a cited PDF page and carry the same evidence into the index and survey."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from core.tool_registry import ToolDefinition, register_tool


def reading_state(paper):
    if any(c.get("status") == "quote_located" for c in paper.get("claim_checks", [])):
        return "claim_evidence_located"
    if paper.get("fulltext_status") == "downloaded":
        return "full_text_obtained"
    if paper.get("abstract"):
        origin = (paper.get("metadata_provenance") or {}).get("abstract") or paper.get("abstract_source")
        # Search-engine snippets and legacy abstracts of unknown origin stay partial.
        if (str(origin).lower() in {"pubmed", "crossref", "openalex", "semantic_scholar", "arxiv"}
                and paper.get("abstract_provenance") in {"source_cache", "source_index"}
                and not paper["abstract"].rstrip().endswith(("...", "…"))):
            return "source_abstract"
        return "snippet"
    return "snippet" if paper.get("snippet") else "metadata_only"


def _manifest(state, index_id):
    row = state.read_artifact(index_id)
    if not row or row.get("type") != "literature_index":
        raise ValueError("literature_index not found")
    manifest = json.loads(row["content"])
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("papers"), list)
            or not all(isinstance(p, dict) for p in manifest["papers"])):
        raise ValueError("index has no paper records")
    return manifest


def _page(paper, number):
    from .archive_papers import _article_dir_name
    from .scihub_fetcher import paper_cache_dir
    import fitz

    if paper.get("fulltext_status") != "downloaded" or not paper.get("pdf_path"):
        raise ValueError("full text unavailable")
    folder = Path(paper_cache_dir()).resolve() / _article_dir_name(paper) / "paper"
    path = Path(paper["pdf_path"]).resolve()
    if not path.is_relative_to(folder) or path.suffix.lower() != ".pdf":
        raise ValueError("PDF outside the archived paper directory")
    with fitz.open(path) as doc:
        if not 1 <= number <= len(doc):
            raise ValueError("page outside PDF")
        # Geometric line sorting interleaves the columns of common journal layouts.
        # Preserve the PDF's text-block order for both display and quote verification.
        text = doc[number - 1].get_text()
    digest = hashlib.sha256(text.encode()).hexdigest()
    return text, digest


async def read_page(state, index_id: str, paper_index: int, page: int, offset: int = 0, **_):
    try:
        papers = _manifest(state, index_id)["papers"]
        if not 0 <= paper_index < len(papers) or offset < 0:
            raise ValueError("invalid paper index or offset")
        text, digest = _page(papers[paper_index], page)
    except (IndexError, ImportError, ValueError, RuntimeError, OSError) as exc:
        return {"status": "error", "error": str(exc)}
    end = offset + 2200
    return {"status": "success", "index_id": index_id, "paper_index": paper_index,
            "page": page, "page_text_sha256": digest, "offset": offset,
            "next_offset": end if end < len(text) else None, "content": text[offset:end],
            "scope": "PDF page text; curves, colours and graphical legends can be absent."}


def _norm(value):
    return " ".join(value.split()).casefold()


def _passage_match(value, text):
    # Literal text can begin or end beside punctuation, but not inside a number.
    left = r"(?<![\d.+−-])" if value[:1].isdigit() else ""
    right = r"(?!\d|\.\d|%)" if value[-1:].isdigit() else ""
    return re.search(left + re.escape(value) + right, text)


def _range_supported(value, quote):
    if not value:
        return True
    # In a table each tested level can be separated by its numerical results.
    levels = re.split(r"\s*[,，、]\s*", _norm(value))
    if not all(re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", v) for v in levels):
        return _passage_match(_norm(value), quote) is not None
    for level in levels:
        match = re.search(r"(?<![\w.+−-])" + re.escape(level) + r"(?!\w|\.\d|%)", quote)
        if match is None:
            return False
        quote = quote[match.end():]
    return True


def _check(paper, note):
    result = {key: note.get(key) for key in ("question", "page", "location", "scope", "quote",
                                               "variable_range", "repeat_unit")}
    result.update(status="unknown", reason=note.get("unknown") or "")
    if result["reason"]:
        result["unknown"] = result["reason"]
        return result
    try:
        text, digest = _page(paper, note.get("page") or 0)
    except (ImportError, ValueError, RuntimeError, OSError) as exc:
        result["reason"] = str(exc)
        return result
    result["page_text_sha256"] = note.get("page_text_sha256") or digest
    quote = _norm(note.get("quote") or "")
    if note.get("page_text_sha256") and note["page_text_sha256"] != digest:
        result["reason"] = "该页已变化，需重新核对"
    elif not result["location"] or not quote or not _passage_match(quote, _norm(text)):
        result["reason"] = "原页未定位到该引文或缺少原文位置"
    elif result["scope"] not in {"passage", "complete_table", "legend_text"}:
        result["reason"] = "仅有片段、图注或不完整表格，待核对完整范围"
    elif (not _range_supported(note.get("variable_range"), quote)
          or not _passage_match(_norm(note.get("repeat_unit") or ""), quote)):
        result["reason"] = "引文无法确认所填变量范围或重复单位"
    else:
        # Confirms only the presence of this scoped passage. The paper as a whole
        # may contain additional experiments, and this is not a semantic verdict.
        result["status"] = "quote_located"
    return result


def _render(report_name, papers):
    lines = [f"# {report_name}", ""]
    for paper in papers:
        lines += [f"## {paper.get('title') or 'Untitled'}", "",
                  f"来源：{paper.get('doi') or paper.get('url') or '未知'} · 阅读状态：{paper['reading_state']}", ""]
        for check in paper.get("claim_checks", []):
            lines.append(f"- {check['question']}")
            if check["status"] == "unknown":
                lines.append("  待核实：" + check["reason"])
            else:
                lines.append(f"  PDF 第 {check['page']} 页，{check['location']}：{check['quote']}")
                for key, label in (("variable_range", "变量范围"), ("repeat_unit", "重复单位")):
                    if check.get(key):
                        lines.append(f"  {label}：{check[key]}")
        lines.append("")
    return "\n".join(lines)


async def save_reading(state, index_id: str, name: str, checks: list[dict], **_):
    try:
        manifest = _manifest(state, index_id)
        papers = manifest["papers"]
        grouped = [{} for _ in papers]
        for i, paper in enumerate(papers):
            for prior in paper.get("claim_checks") or []:
                grouped[i][prior["question"]] = prior
        for note in checks:
            i = note["paper_index"]
            if not 0 <= i < len(papers) or not str(note.get("question") or "").strip():
                raise ValueError("invalid paper index or missing question")
            grouped[i][note["question"]] = note
        for paper, notes in zip(papers, grouped):
            paper["claim_checks"] = [_check(paper, note) for note in notes.values()]
            paper["reading_state"] = reading_state(paper)
    except (KeyError, TypeError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    source = state.save_artifact(artifact_type="literature_index", name=name,
                                 content=json.dumps(manifest, ensure_ascii=False),
                                 metadata={"paper_count": len(papers), "source_index": index_id})
    report = state.save_artifact(artifact_type="survey_report", name=name,
                                 content=_render(name, papers),
                                 metadata={"reading_index": source["id"]})
    return {"status": "success", "reading_index": source["id"], "report": report["id"],
            "unresolved": [{"paper_index": i, "question": c["question"], "reason": c["reason"]}
                           for i, p in enumerate(papers) for c in p["claim_checks"] if c["status"] == "unknown"]}


_coordinates = {"index_id": {"type": "string"}, "paper_index": {"type": "integer", "minimum": 0},
                "page": {"type": "integer", "minimum": 1}}
register_tool(ToolDefinition(
    name="read_literature_page",
    description="Read one archived PDF page by its one-based page number; follow next_offset within this page.",
    parameters_schema={"type": "object", "properties": {**_coordinates, "offset": {"type": "integer", "minimum": 0}},
                       "required": ["index_id", "paper_index", "page"]},
    allowed_node_types=["literature"], risk_level="low",
), read_page)

register_tool(ToolDefinition(
    name="save_literature_reading",
    description="Re-read cited PDF pages, save a literature_index and a survey_report from the same facts and gaps. "
                "Provide exact short quotes. Use unknown for missing measurements, unread legends or conflicting notes. "
                "A located quote supports only what the specified passage says.",
    parameters_schema={"type": "object", "properties": {
        "index_id": _coordinates["index_id"], "name": {"type": "string"},
        "checks": {"type": "array", "items": {"type": "object", "properties": {
            "paper_index": _coordinates["paper_index"], "page": _coordinates["page"],
            "question": {"type": "string"}, "location": {"type": "string"},
            "page_text_sha256": {"type": "string", "description": "Optional page digest from read_literature_page."},
            "scope": {"type": "string", "enum": ["passage", "complete_table", "legend_text", "partial_table", "caption_only"]},
            "quote": {"type": "string", "maxLength": 900}, "variable_range": {"type": "string"},
            "repeat_unit": {"type": "string"}, "unknown": {"type": "string"}},
            "required": ["paper_index", "question"]}}}, "required": ["index_id", "name", "checks"]},
    allowed_node_types=["literature"], risk_level="low",
), save_reading)
