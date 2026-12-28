"""Source reading and evidence-bound scientific consultation for the author."""
from __future__ import annotations

import hashlib
from typing import Any

from core.tool_catalog import load_group
from core.tool_registry import ToolDefinition, register_tool
from .w_common import craft, load_genre, paper_dir
from .w_claims import build_final_claim_targets as build_final_claim_targets
from .w_claims import read_claim_context, _resolve_source, _source_label

_GUIDES = {
    "author": "author_workflow", "evidence": "claim_verification",
    "editing": "scientific_editing", "abstract": "abstract_title",
    "introduction": "introduction", "methods": "methods", "results": "results",
    "discussion": "discussion_conclusion", "conclusion": "discussion_conclusion",
    "figures": "figures",
    "latex": "latex_conventions", "bibliography": "bibliography",
    "structure": "structure_selection", "theory": "research_theory",
    "numerical": "research_numerical", "systems": "research_systems",
    "empirical": "research_empirical", "review": "research_review",
    "resources": "research_resources", "venue": "venue_selection",
}


# Compatibility import: existing consumers and tests keep this public name.
from shared.lib.source_text import source_text, source_observation


def _source_revision(state: Any, args: dict):
    from shared.lib.source_text import file_revision

    return file_revision(_resolve_source(state, args["path"]))


async def _read_writing_source(state: Any, path: str, offset: int = 0,
                               max_chars: int = 18000, **_: Any) -> dict:
    from shared.lib.external_content import frame_payload
    try:
        resolved = _resolve_source(state, path)
    except (ValueError, OSError) as exc:
        return {"status": "error", "error": str(exc)}
    try:
        raw = resolved.read_bytes()
        text, method = source_text(resolved, raw=raw)
    except Exception as exc:
        return {"status": "error", "path": str(resolved),
                "error": f"Extraction failed: {type(exc).__name__}: {exc}", "verified": False}
    start = max(0, int(offset))
    budget = max(1000, min(int(max_chars), 60000))
    end = min(len(text), start + budget)
    state.files_read.add(str(resolved))
    paths = state.hook_state.setdefault("writing_evidence_paths", [])
    relative = _source_label(state, resolved)
    if relative not in paths:
        paths.append(relative)
    result = {"status": "success", "path": relative, "extraction": method,
              "sha256": hashlib.sha256(raw).hexdigest(),
              "content": text[start:end], "offset": start, "total_chars": len(text),
              "truncated": end < len(text), "next_offset": end if end < len(text) else None,
              "_source_observations": [source_observation(path=resolved,
                  sha256=hashlib.sha256(raw).hexdigest(), extraction=method,
                  offset=start, content=text[start:end], total_chars=len(text))],
              "note": ("No extractable text; scanned content needs OCR/visual inspection."
                       if not text.strip() else "Extracted source data, not verified scientific conclusions.")}
    return frame_payload(result, via="resources", source=relative)


def manuscript_genre(brief, profile, inputs, language_body=""):
    """Use the same language selection in automatic and requested author guidance."""
    from .w_brief import _lang_code
    from .w_common import list_genres

    language = _lang_code(
        language_body or (brief.get("language") or {}).get("body")
        or profile.get("language") or inputs.get("language_body"), "",
    )
    genre_id = brief.get("genre") or inputs.get("genre")
    if language in ("zh", "en") and genre_id in (None, "", "sci_article_zh", "sci_article_en"):
        genre_id = "sci_article_" + language
    if genre_id in list_genres():
        return load_genre(genre_id)
    return {
        "reader": "Follow the intended readership in the assignment.",
        "style": "Use the manuscript's requested language. State the finding in the terms "
                 "used to measure it. Distinguish observation, interpretation and limitations.",
    }


async def _load_writing_guidance(state: Any, topic: str = "author", refresh_context: bool = False,
                                 language_body: str = "", **_: Any) -> dict:
    from .w_argument import argument_context
    from .w_brief import load_brief, load_outline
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
    # Before a brief or template exists the author may only have the user's request.
    # Never guess the manuscript language from the conversation or the venue.
    genre = manuscript_genre(brief, profile, inputs, language_body)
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


async def _consult_scientific_evidence(state, question, evidence_path="", artifact_id="", **_):
    """Analysis can assess a cited result; this is not a general-purpose worker."""
    from nodes.writing.scientific_consultation import consult, consultation_request

    if not isinstance(question, str) or not question.strip() or not (evidence_path or artifact_id):
        return {"status": "error", "error": "Provide a scientific question and its source file or artifact ID. Build/environment work belongs to the manuscript tools."}
    try:
        source = _resolve_source(state, evidence_path) if evidence_path else None
    except (OSError, ValueError, TypeError) as exc:
        return {"status": "error", "error": str(exc)}
    return await consult(state, consultation_request(question, evidence_path=source, artifact_id=artifact_id))


async def _recover_scientific_evidence(arguments, *, state, tool_call_id):
    from shared.tools.run_node import _recover_run_node
    return await _recover_run_node({"node_type": "analysis"}, state=state, tool_call_id=tool_call_id)


register_tool(ToolDefinition(
    name="consult_scientific_evidence",
    description=(
        "Check counts and ratios yourself. Ask Analysis for key calculations requiring code "
        "or a requested independent check. In authorized research, ask which comparison could "
        "change the conclusion or contribution. Supply evidence_path or artifact_id. Reuse "
        "prior checks; explain what is still disputed and why. Not for TeX, files or figures."),
    parameters_schema={"type": "object", "properties": {
        "question": {"type": "string"}, "evidence_path": {"type": "string"}, "artifact_id": {"type": "string"}},
        "required": ["question"]}, allowed_node_types=["writing"], risk_level="medium",
    interrupted_recovery=_recover_scientific_evidence), _consult_scientific_evidence)


register_tool(ToolDefinition(
    name="read_writing_source", replayable_read=True, read_revision=_source_revision,
    description="Read original project evidence or manuscript text/PDF with provenance and character pagination. JSON/CSV/LaTeX need no Markdown headings. Extraction does not verify claims; follow next_offset when truncated.",
    parameters_schema={"type": "object", "properties": {
        "path": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
        "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000}}, "required": ["path"]},
    allowed_node_types=["writing", "_reviewer"], risk_level="low"), _read_writing_source)

register_tool(ToolDefinition(
    name="load_writing_guidance", replayable_read=True,
    description=(
        "Read a craft guide with the current assignment and argument. Use discussion "
        "once for both discussion and conclusion; conclusion opens that same guide. "
        "This does not draft text or call another model."),
    parameters_schema={"type": "object", "properties": {"topic": {"type": "string", "enum": list(_GUIDES)},
        "language_body": {"type": "string", "enum": ["zh", "en"],
            "description": "Language of the requested manuscript, not of the chat. "
                           "Specify it if calling before the brief or format exists."},
        "refresh_context": {"type": "boolean", "description": "Re-read current claim/evidence/calculation files from the last active editing context."}}},
    allowed_node_types=["writing"], risk_level="low"), _load_writing_guidance)


_SELECTOR = {"type": "object", "properties": {
    "path": {"type": "string"}, "offset": {"type": "integer", "minimum": 0},
    "start_line": {"type": "integer", "minimum": 1}, "end_line": {"type": "integer", "minimum": 1},
    "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000}}, "required": ["path"]}

register_tool(ToolDefinition(
    name="read_claim_context", replayable_read=True,
    description=("Read the actual final manuscript passages alongside selected original evidence and saved calculation outputs in one context. "
                 "Omit targets for current author passages or the reviewer's assigned frozen passages. "
                 "This does not verify claims or call a model; compare definitions, units, denominators, status, scope and counterexamples. "
                 "Source PDF plots require inspect_visual_source for actual pixels. Follow pagination. Read-only and project-scoped."),
    parameters_schema={"type": "object", "properties": {
        "question": {"type": "string"},
        "targets": {"type": "array", "items": _SELECTOR, "description": "Manuscript source paths and ranges. Reviewers read only the captured version."},
        "evidence": {"type": "array", "items": _SELECTOR, "description": "Original records/data/code/manuscripts. A source manuscript can contain errors."},
        "calculations": {"type": "array", "items": _SELECTOR, "description": "Previously saved analysis script/output files, not independent research evidence."},
        "include_argument": {"type": "boolean"}}},
    allowed_node_types=["writing", "_reviewer"], risk_level="low"), _read_claim_context)


register_tool(ToolDefinition(
    name="load_tool_group", allowed_node_types=["writing"], workspace_access="none",
    description="Expose one group of available tools on subsequent requests. Loading a different "
                "group replaces the previous selection. Common editing tools stay available.",
    parameters_schema={"type": "object", "properties": {"group": {"type": "string"}},
                       "required": ["group"]},
), load_group)
