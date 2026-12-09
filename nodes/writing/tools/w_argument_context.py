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
    "draft's status/interpretation is a claim to test, not validation. Distinguish an exact "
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
    if metadata.get("revision_context"):
        subject["revision_context_locator"] = {"artifact_id": identifier, "version": record["version"],
                                               "metadata_key": "revision_context"}
    return record, path, raw, subject


def _parts(state):
    if state.node_type == "_reviewer":
        record, path, raw, subject = frozen_review_subject(state)
        return [(path, record["content"], raw)], subject
    paths = project_tex_sources(state)
    spec = project_spec(state)
    entry = (Path(spec["root"]) / spec["main_tex"]).resolve()
    paths = sorted(paths, key=lambda path: (path.resolve() != entry, str(path)))
    parts = []
    for path in paths:
        raw = path.read_bytes()
        parts.append((path, raw.decode("utf-8-sig"), raw))
    return parts, {"kind": "current_project_sources", "main_entry": str(entry),
                   "note": "Source-file order is navigation; follow the main entry's input/include sequence. No TeX macro expansion is claimed."}



async def _read_argument_context(state, offset=0, max_chars=36000, expected_revision="", **_):
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return {"status": "error", "error": "offset must be a nonnegative character position"}
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1000 <= max_chars <= 60000:
        return {"status": "error", "error": "max_chars must be1000–60000"}
    try:
        parts, subject = _parts(state)
    except (ValueError, OSError, UnicodeError) as exc:
        return {"status": "error", "error": str(exc)}
    revision = "sha256:" + hashlib.sha256(json.dumps(
        [(str(path), hashlib.sha256(raw).hexdigest()) for path, _, raw in parts],
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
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


register_tool(ToolDefinition(
    name="read_argument_context", replayable_read=True,
    description="Read the whole actual manuscript, including definitions and Methods, once with source/heading navigation and character pagination. Reviewers get their frozen native subject, not later files. Reconstruct and challenge the central inference before passage-by-passage checking; this tool performs no scientific judgment or model call.",
    parameters_schema={"type": "object", "properties": {
        "offset": {"type": "integer", "minimum": 0},
        "expected_revision": {"type": "string", "description": "Pass the previous result's revision when following next_offset, to avoid mixing edited manuscript versions."},
        "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000}}},
    allowed_node_types=["writing", "_reviewer"], risk_level="low"), _read_argument_context)
