"""Read the whole scientific argument without duplicating a target registry.

No model call or correctness label. The reader still has to reconstruct and
test the connection from the promised question to the actual measured result.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from core.tool_registry import ToolDefinition, register_tool
from shared.lib.external_content import frame_payload
from shared.lib.source_text import source_observation
from .w_common import worktree_root
from .w_project import project_spec, project_tex_sources

ARGUMENT_QUESTION = (
    "Reconstruct the paper's central inference in your own words: what question or construct "
    "is promised, what quantity is actually defined/measured, which result connects them, "
    "and under what assumptions does it support the conclusion? Try to break that connection "
    "using a concrete counterexample, a basic admissibility constraint, a limit, a matched "
    "comparison or an alternative explanation derived from the actual methods. A source "
    "draft's interpretation needs checking. Where the advance rests on a comparison, "
    "verify what the predecessor actually measured and what was reconstructed later. "
    "Distinguish an exact "
    "identity, numerical consistency and evidence of a physical/causal mechanism. Missing "
    "raw data does not excuse contradictions derivable from the supplied definitions. "
    "Do not invent missing premises; narrow or remove an unsupported assertion across "
    "title, abstract, methods, results, figures and conclusions."
)


def _heading_locations(text):
    # Navigation only; unusual headings/macros remain readable in the full text.
    return [{"heading": m.group(2), "line": text.count("\n", 0, m.start()) + 1}
            for m in re.finditer(r"\\((?:sub)*section)\*?(?:\[[^\]]*\])?\s*\{([^{}]*)\}", text)]


def _read_spans(text, start, stop):
    """Exact contiguous source spans; structural boundaries, no topic selection."""
    from .w_claims import _mask_comments

    boundaries = {start, stop}
    for match in re.finditer(r"\\(?:(?:sub)*section\*?(?:\[[^\]]*\])?\s*\{|begin\{abstract\})", _mask_comments(text)):
        if start < match.start() < stop:
            boundaries.add(match.start())
    ordered = sorted(boundaries)
    for first, last in zip(ordered, ordered[1:]):
        while first < last:
            end = min(first + 6000, last)
            if end < last:
                paragraph = text.rfind("\n\n", first + 3000, end)
                if paragraph >= 0:
                    end = paragraph + 2
            yield first, end
            first = end


def frozen_review_subject(state):
    """Both whole-paper and passage reads start at the same native manuscript."""
    from core.review_revision import _record

    assignment = state.hook_state.get("node_inputs") or {}
    identifier = assignment.get("artifact_id")
    if not identifier:
        raise ValueError("No actual native review subject")
    record = _record(state, identifier)
    if assignment.get("subject_version", record["version"]) != record["version"]:
        raise ValueError("Native manuscript version differs from the review assignment")
    path = state.find_artifact_path(identifier)
    if path is None or record.get("type") != "manuscript":
        raise ValueError("Actual manuscript review snapshot is unavailable")
    raw = path.read_bytes()
    if raw.decode("utf-8-sig") != record["content"]:
        raise ValueError("Actual review snapshot changed during reading")
    metadata = record.get("metadata") or {}
    subject = {"kind": "native_review_subject", "artifact_id": identifier,
               "version": record["version"], "content_hash": record["content_hash"],
               "source_revision": metadata.get("source_revision"), "pdf_sha256": metadata.get("pdf_sha256")}
    from core.review_dialogue import reading_view
    metadata = reading_view(state, record)["metadata"]
    if metadata.get("dialogue_available"):
        subject["dialogue_available"] = metadata["dialogue_available"]
    if metadata.get("scientific_revision_scope"):
        subject["scientific_revision_scope"] = metadata["scientific_revision_scope"]
    if metadata.get("revision_context"):
        subject["revision_context_locator"] = {"artifact_id": identifier, "version": record["version"],
                                               "metadata_key": "revision_context"}
    return record, path, raw, subject


def _parts(state, *, selected=False):
    if state.node_type == "_reviewer":
        record, path, raw, subject = frozen_review_subject(state)
        return [(path, record["content"], raw)], subject
    spec = project_spec(state)
    entry = (Path(spec["root"]) / spec["main_tex"]).resolve()
    subject = {"kind": "current_project_sources", "main_entry": str(entry),
               "note": "Source-file order is navigation; follow the main entry's input/include sequence. No TeX macro expansion is claimed."}
    if selected:
        # A pre-build manifest may contain unrelated draft/template TeX. Use
        # the selected entry and its literal includes for automatic reading.
        from .w_structure import _literal_document
        _, files, missing, dynamic, cycles, _ = _literal_document(spec, preview=True, tex_only=True)
        paths = [Path(spec["root"]) / name for name in files]
        subject["unresolved_includes"] = bool(missing or dynamic or cycles)
    else:
        paths = sorted(project_tex_sources(state), key=lambda path: (path.resolve() != entry, str(path)))
    parts = []
    for path in paths:
        raw = path.read_bytes()
        parts.append((path, raw.decode("utf-8-sig"), raw))
    return parts, subject


def argument_revision(parts):
    """Identify the very same source bytes in author views and paged reads."""
    return "sha256:" + hashlib.sha256(json.dumps(
        [(str(path), hashlib.sha256(raw).hexdigest()) for path, _, raw in parts],
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


async def _read_argument_context(state, offset=0, max_chars=36000, expected_revision="", revision_offset=None, **_):
    if revision_offset is not None:
        if type(revision_offset) is not int or revision_offset < 0 or state.node_type != "writing":
            return {"status": "error", "error": "revision_offset selects a nonnegative row in the author's source comparison"}
        from nodes.writing.revision_context import author_revision_context
        from .w_claims import build_final_claim_targets
        result = author_revision_context(state, build_final_claim_targets(state), project_spec(state),
                                        offset=revision_offset, expected_revision=expected_revision)
        if not result:
            return {"status": "unavailable", "note": "No earlier manuscript or assigned scientific opinion is available for this comparison."}
        return frame_payload({"status": "success", **result}, via="resources", source="assigned manuscript revision sources")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return {"status": "error", "error": "offset must be a nonnegative character position"}
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1000 <= max_chars <= 60000:
        return {"status": "error", "error": "max_chars must be1000–60000"}
    try:
        automatic = state.hook_state.get("writing_editorial_context") or {}
        selected = bool(expected_revision and expected_revision == automatic.get("revision"))
        parts, subject = _parts(state, selected=selected)
    except (ValueError, OSError, UnicodeError) as exc:
        return {"status": "error", "error": str(exc)}
    revision = argument_revision(parts)
    if expected_revision and expected_revision != revision:
        return {"status": "changed", "revision": revision,
                "error": "Manuscript bytes changed between reads; restart at offset0 rather than combine revisions."}
    root = worktree_root(state)
    total, remaining, excerpts, observations, navigation = 0, max_chars, [], [], []
    for path, text, raw in parts:
        label = path.relative_to(root).as_posix() if root and path.is_relative_to(root) else str(path)
        digest = hashlib.sha256(raw).hexdigest()
        navigation.append({"path": label, "sha256": "sha256:" + digest, "characters": len(text),
                           "global_offset": total, "headings": _heading_locations(text)})
        start = max(0, offset - total)
        if start < len(text) and remaining:
            stop = min(len(text), start + remaining)
            for begin, end in _read_spans(text, start, stop):
                content = text[begin:end]
                index = len(excerpts)
                excerpts.append({"path": label, "offset": begin, "start_line": text.count("\n", 0, begin) + 1,
                    "sha256": "sha256:" + digest, "role": "manuscript", "content": content,
                    "next_file_offset": end if end < len(text) else None})
                observations.append({**source_observation(path=path, sha256=digest, extraction="utf8",
                    offset=begin, content=content, total_chars=len(text)), "role": "manuscript",
                    "content_path": f"manuscript.{index}.content"})
            state.files_read.add(str(path))
            remaining -= stop - start
        total += len(text)
    end = min(total, offset + max_chars)
    result = {"status": "success", "subject": subject, "manuscript": excerpts,
        "sources": navigation, "revision": revision, "offset": offset, "total_chars": total,
        "truncated": end < total, "next_offset": end if end < total else None,
        "reasoning_question": ARGUMENT_QUESTION, "_source_observations": observations,
        "note": "Actual whole-manuscript sources, not an author summary or a scientific pass. Continue with next_offset and expected_revision=revision; read original evidence separately. In reviewer scope these are the exact frozen subject bytes."}
    state.hook_state["writing_argument_navigation"] = {"subject": subject,
        "sources": [{k: v for k, v in row.items() if k != "headings"} for row in navigation],
        "last_read_offset": offset, "next_offset": result["next_offset"]}
    state.append_transcript("writing_argument_context_read", subject=subject,
        offset=offset, next_offset=result["next_offset"], total_chars=total,
        sources=[{"path": row["path"], "sha256": row["sha256"]} for row in navigation])
    return frame_payload(result, via="resources", source="actual whole manuscript argument")


def _compact_argument_context(content):
    """Keep a manuscript page attached to its subject and source cursor."""
    data = json.loads(content)
    compact = {k: data[k] for k in ("status", "revision", "next_offset", "next_revision_offset") if k in data}
    subject = data.get("subject")
    if isinstance(subject, dict):
        identity = {k: subject[k] for k in (
            "kind", "artifact_id", "version", "content_hash", "source_revision", "pdf_sha256",
        ) if k in subject}
        if scope := subject.get("scientific_revision_scope"):
            if len(json.dumps(scope, ensure_ascii=False).encode("utf-8")) <= 900:
                identity["scientific_revision_scope"] = scope
            else:
                identity["scientific_revision_scope_locator"] = {
                    "artifact_id": subject["artifact_id"], "version": subject["version"],
                    "metadata_key": "scientific_revision_scope",
                }
        compact["subject"] = identity
    return json.dumps(compact, ensure_ascii=False)


register_tool(ToolDefinition(
    name="read_argument_context", replayable_read=True, result_compactor=_compact_argument_context,
    description="Read the whole actual manuscript, including definitions and Methods, once with source/heading navigation and character pagination. Reviewers get their frozen native subject, not later files. Reconstruct and challenge the central inference before passage-by-passage checking; this tool performs no scientific judgment or model call.",
    parameters_schema={"type": "object", "properties": {
        "offset": {"type": "integer", "minimum": 0},
        "revision_offset": {"type": "integer", "minimum": 0, "description": "Author only. Read a page of earlier/current passages and table data alongside the assigned scientific findings. Follow next_revision_offset with expected_revision."},
        "expected_revision": {"type": "string", "description": "Pass the previous result's revision when following next_offset, to avoid mixing edited manuscript versions."},
        "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000}}},
    allowed_node_types=["writing", "_reviewer"], risk_level="low"), _read_argument_context)
