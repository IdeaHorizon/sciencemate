"""Direct, source-aware capabilities for the real author (no model calls)."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from core.tool_registry import ToolDefinition, register_tool
from .w_common import craft, load_genre, paper_dir, worktree_root
from .w_claims import build_final_claim_targets, read_claim_context, _read_selector, _resolve_source

_GUIDES = {
    "author": "author_workflow", "evidence": "claim_verification",
    "editing": "scientific_editing", "abstract": "abstract_title",
    "introduction": "introduction", "methods": "methods", "results": "results",
    "discussion": "discussion_conclusion", "figures": "figures",
    "latex": "latex_conventions", "bibliography": "bibliography",
    "structure": "structure_selection", "theory": "research_theory",
    "numerical": "research_numerical", "systems": "research_systems",
    "empirical": "research_empirical", "review": "research_review",
    "resources": "research_resources", "venue": "venue_selection",
}


# Compatibility import: existing consumers and tests keep this public name.
from shared.lib.source_text import source_text


async def _read_writing_source(state: Any, path: str, offset: int = 0,
                               max_chars: int = 18000, member: str | list[str] | None = None, **_: Any) -> dict:
    from shared.lib.external_content import frame_payload
    try:
        resolved = _resolve_source(state, path)
    except (ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}
    try:
        item = _read_selector(state, {"path": str(resolved), "member": member,
                                     "offset": offset, "max_chars": max_chars}, "evidence")
    except Exception as exc:
        return {"status": "error", "path": str(resolved),
                "error": f"Extraction failed: {type(exc).__name__}: {exc}", "verified": False}
    relative = item["path"]
    result = {**item, "status": "success", "sha256": item["sha256"].removeprefix("sha256:")}
    if item["extraction"] in {"zip_index", "tar_index"}:
        result["note"] = "Archived file names. Select a member to read its contents."
    elif item["extraction"] == "pdf_text" and not item["total_chars"]:
        result["note"] = "No extractable text; scanned content needs OCR/visual inspection."
    return frame_payload(result, via="resources", source=relative)


async def _load_writing_guidance(state: Any, topic: str = "author", refresh_context: bool = False,
                                 **_: Any) -> dict:
    from .w_brief import load_brief, load_outline
    from .w_argument import argument_context
    from .w_project import project_spec
    if topic not in _GUIDES:
        return {"status": "error", "topics": list(_GUIDES), "error": "Choose a listed craft topic"}
    brief = load_brief(state) or {}
    inputs = state.hook_state.get("node_inputs") or {}
    from .w_format import format_context
    profile = format_context(state)
    if topic in {"theory", "numerical", "systems", "empirical", "review", "resources"}:
        selected = state.hook_state.setdefault("writing_research_guidance", [])
        if topic not in selected:
            selected.append(topic)
    language = (brief.get("language") or {}).get("body") or profile.get("language") or inputs.get("language_body") or "en"
    genre = load_genre(brief.get("genre") or ("sci_article_zh" if language == "zh" else "sci_article_en"))
    result = {"status": "success", "topic": topic, "guidance": craft(_GUIDES[topic]),
            "reader": genre["reader"], "style": genre["style"], "brief": brief,
            "original_request": inputs.get("research_question", ""),
            "requested_revisions": inputs.get("rewrite_spec", ""),
            "argument": argument_context(brief, load_outline(state)),
            "manuscript_project": project_spec(state),
            "format_selection": profile,
            "research_guidance_used": state.hook_state.get("writing_research_guidance") or [],
            "working_argument_path": str(paper_dir(state) / "argument.md"),
            "note": "Use this as author guidance; edit the real manuscript yourself."}
    argument = paper_dir(state) / "argument.md"
    if argument.is_file():
        raw = argument.read_bytes()
        text = raw.decode("utf-8-sig")
        result["working_argument"] = {"content": text[:18000],
            "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
            "truncated": len(text) > 18000, "next_offset": 18000 if len(text) > 18000 else None,
            "note": "Current working memory, not independent scientific evidence."}
    active = state.hook_state.get("writing_active_claim_context") or {}
    result["active_claim_context"] = active
    if refresh_context:
        selectors = active.get("selectors") or {}
        result["current_claim_context"] = read_claim_context(state, question=active.get("question") or "",
                                                            **selectors)
    return result


async def _read_claim_context(state: Any, **kwargs: Any) -> dict:
    return read_claim_context(state, **kwargs)


_MEMBER = {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4}],
           "description": "Exact ZIP/TAR member, or a sequence of names for nested archives"}


register_tool(ToolDefinition(
    name="read_writing_source", replayable_read=True,
    description="Read original project evidence or manuscript text/PDF with provenance and character pagination. ZIP/TAR returns its index; pass member to read an archived file (a list for nested containers). JSON/CSV/LaTeX need no Markdown headings. Extraction does not verify claims; follow next_offset when truncated.",
    parameters_schema={"type": "object", "properties": {
        "path": {"type": "string"}, "member": _MEMBER, "offset": {"type": "integer", "minimum": 0},
        "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000}}, "required": ["path"]},
    allowed_node_types=["writing", "research", "analysis", "_reviewer"], risk_level="low"), _read_writing_source)

register_tool(ToolDefinition(
    name="load_writing_guidance", replayable_read=True,
    description="Load one scientific writing craft guide alongside the actual task, brief and whole-paper argument. This does not draft text or call another model.",
    parameters_schema={"type": "object", "properties": {"topic": {"type": "string", "enum": list(_GUIDES)},
        "refresh_context": {"type": "boolean", "description": "Re-read current claim/evidence/calculation files from the last active editing context."}}},
    allowed_node_types=["writing", "research"], risk_level="low"), _load_writing_guidance)


_SELECTOR = {"type": "object", "properties": {
    "path": {"type": "string"}, "member": _MEMBER, "offset": {"type": "integer", "minimum": 0},
    "start_line": {"type": "integer", "minimum": 1}, "end_line": {"type": "integer", "minimum": 1},
    "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000}}, "required": ["path"]}

register_tool(ToolDefinition(
    name="read_claim_context", replayable_read=True,
    description=("Read the actual final manuscript passages alongside selected original evidence and saved calculation outputs in one context. "
                 "Omit targets to locate title/abstract/results/conclusions/captions/tables in the author workspace or assigned review snapshot. Explicit paths read project files. "
                 "This does not verify claims or call a model; compare definitions, units, denominators, status, scope and counterexamples. "
                 "Source PDF plots require inspect_visual_source for actual pixels. Follow pagination. Read-only and project-scoped."),
    parameters_schema={"type": "object", "properties": {
        "question": {"type": "string"},
        "issue_key": {"type": "string", "description": "For an author or Analysis, open a recorded objection next to current paper passages. Reads matching cited text at its original location by default, identifies revised files and lists images for pixel inspection. Supply separate upstream evidence to test the suggested repair."},
        "targets": {"type": "array", "items": _SELECTOR, "description": "Exact current manuscript locations; default is current final-claim groups."},
        "evidence": {"type": "array", "items": _SELECTOR, "description": "Original records/data/code/manuscripts. A source manuscript can contain errors."},
        "calculations": {"type": "array", "items": _SELECTOR, "description": "Previously saved analysis script/output files, not independent research evidence."},
        "include_argument": {"type": "boolean"}}},
    allowed_node_types=["writing", "research", "analysis", "_reviewer"], risk_level="low"), _read_claim_context)
