"""Read the current claim, its evidence and calculations together.

This is a source/context tool, not a scientific approval service. Targets are
locations in the real manuscript, not model-created claims or a fact database.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .w_common import graphics_files, manuscript_dir, paper_dir, worktree_root


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _mask_comments(text: str) -> str:
    # Preserve offsets/line numbers while ignoring commented TeX commands.
    lines = []
    for line in text.splitlines(keepends=True):
        for index, char in enumerate(line):
            if char != "%":
                continue
            slashes = len(line[:index]) - len(line[:index].rstrip("\\"))
            if not slashes % 2:
                end = len(line.rstrip("\r\n"))
                line = line[:index] + " " * (end - index) + line[end:]
                break
        lines.append(line)
    return "".join(lines)


def _brace_end(text: str, opening: int) -> int | None:
    depth = 0
    escaped = False
    for index in range(opening, len(text)):
        char = text[index]
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _chunks(text: str, start: int, end: int, limit: int = 3600):
    while start < end:
        stop = min(end, start + limit)
        if stop < end:
            paragraph = text.rfind("\n\n", start + limit // 2, stop)
            if paragraph >= 0:
                stop = paragraph
        if text[start:stop].strip():
            yield start, stop
        start = stop
        while start < end and text[start].isspace():
            start += 1


def _target_spans(path: Path, text: str):
    """Locate scientific output groups without guessing whether they are true."""
    masked = _mask_comments(text)
    spans = []
    for match in re.finditer(r"\\(title|caption)\*?(?:\[[^\]]*\])?\s*\{", masked):
        opening = masked.index("{", match.start())
        end = _brace_end(masked, opening)
        if end:
            spans.append((match.group(1), match.start(), end))
    for match in re.finditer(r"\\begin\{(abstract|table\*?|tabular\*?|tabularx|longtable)\}", masked):
        closing = re.search(r"\\end\{" + re.escape(match.group(1)) + r"\}", masked[match.end():])
        if closing:
            kind = "abstract" if match.group(1) == "abstract" else "table"
            spans.append((kind, match.start(), match.end() + closing.end()))
    sections = []
    for match in re.finditer(r"\\((?:sub)*section)\*?(?:\[[^\]]*\])?\s*\{", masked):
        opening = masked.index("{", match.start())
        end = _brace_end(masked, opening)
        if end:
            heading = masked[opening + 1:end - 1].strip()
            sections.append((match.start(), end, match.group(1).count("sub"), heading))
    for index, (start, body, level, heading) in enumerate(sections):
        if not re.search(r"\b(results?|discussion|conclusions?|summary)\b|结果|讨论|结论|总结", heading, re.I):
            continue
        end = next((item[0] for item in sections[index + 1:] if item[2] <= level), len(text))
        kind = "conclusion" if re.search(r"conclusion|结论|总结", heading, re.I) else "result_or_interpretation"
        spans.append((kind, start, end))
    # Fragment-based projects often have a naked abstract and section headings in
    # separate files. Support those without requiring that project layout.
    stem = path.stem.casefold()
    if stem in {"abstract", "summary", "摘要"} and not any(k == "abstract" for k, *_ in spans):
        spans.append(("abstract", 0, len(text)))
    if stem in {"results", "discussion", "conclusion", "conclusions", "结果", "讨论", "结论"} and not sections:
        spans.append(("conclusion" if "conclu" in stem or stem == "结论" else "result_or_interpretation", 0, len(text)))
    # Discovery headings and letter-style manuscripts need no canonical Results
    # heading. Cover every remaining active body passage, including naked input
    # fragments. This is conservative source navigation, not semantic proof or
    # TeX macro expansion. Preamble and explicit bibliographic bodies are omitted.
    document = re.search(r"\\begin\s*\{document\}", masked)
    body_start = document.end() if document else 0
    ending = re.search(r"\\end\s*\{document\}", masked[body_start:])
    body_end = body_start + ending.start() if ending else len(text)
    excluded = [(start, end) for _, start, end in spans]
    for match in re.finditer(r"\\begin\{thebibliography\}", masked):
        closing = re.search(r"\\end\{thebibliography\}", masked[match.end():])
        excluded.append((match.start(), match.end() + closing.end() if closing else body_end))
    for index, (start, _, level, heading) in enumerate(sections):
        if re.fullmatch(r"references|bibliography|参考文献", heading, re.I):
            excluded.append((start, next((item[0] for item in sections[index + 1:]
                                         if item[2] <= level), body_end)))
    # Do not create extra claims for the standalone bibliography/metadata calls.
    for match in re.finditer(r"\\(?:bibliography|bibliographystyle|printbibliography|maketitle)\b(?:\[[^\]]*\])?(?:\s*\{[^{}]*\})?", masked):
        excluded.append((match.start(), match.end()))
    cursor = body_start
    for start, end in sorted(excluded):
        start, end = max(body_start, start), min(body_end, end)
        if end <= cursor:
            continue
        if start > cursor and masked[cursor:start].strip():
            spans.append(("body_passage", cursor, start))
        cursor = max(cursor, end)
    if cursor < body_end and masked[cursor:body_end].strip():
        spans.append(("body_passage", cursor, body_end))
    # Give a reader the literal quantified statement as a distinct target.
    # Keep the existing body passages intact for historical review IDs.
    for match in re.finditer(r"\\begin\{(theorem|lemma|proposition|corollary|conjecture|claim)(\*?)\}", masked):
        environment = match.group(1) + match.group(2)
        closing = re.search(r"\\end\{" + re.escape(environment) + r"\}", masked[match.end():])
        if closing:
            spans.append(("formal_statement", match.start(), match.end() + closing.end()))
    # Avoid duplicate nested table/tabular or section/subsection coverage.
    unique = []
    for kind, start, end in sorted(set(spans), key=lambda item: (item[0], item[1], -item[2])):
        if any(old_kind == kind and old_start <= start and old_end >= end
               for old_kind, old_start, old_end in unique):
            continue
        unique.append((kind, start, end))
    return unique


def _figure_inputs(text: str, compiled: set[str]):
    """Map literal figure declarations to unambiguous inputs actually seen by the compiler."""
    masked = _mask_comments(text)
    for figure in re.finditer(r"\\begin\s*\{(figure\*?|wrapfigure|sidewaysfigure\*?)\}(.*?)\\end\s*\{\1\}", masked, re.S):
        paths = set()
        for name in graphics_files(figure[2]):
            literal = Path(name)
            if literal.is_absolute() or not literal.parts:
                continue
            matches = []
            for entry in compiled:
                candidate = Path(entry)
                if (candidate.parts[-len(literal.parts):] == literal.parts
                        or candidate.with_suffix("").parts[-len(literal.parts):] == literal.parts):
                    matches.append(entry)
            if len(matches) == 1:
                paths.add(matches[0])
        if paths:
            yield figure.start(), figure.end(), re.findall(r"\\label\s*\{([^{}]+)\}", figure[2]), paths


def build_final_claim_targets(state: Any, *, render: dict | None = None) -> list[dict]:
    """Locations in the current actual compilation sources, for native review.

    Raw TeX is intentional: macro expansion, interpretation, equations and source
    contradictions require the real PDF/evidence and scientific judgment.
    """
    from .w_study_claims import topics
    from .w_project import compilation_manifest, project_tex_sources

    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    compiled_graphics = set()
    manifest = (render or {}).get("source_manifest") or compilation_manifest(state)
    for item in manifest.get("files") or []:
        path = (root / item["path"]).resolve()
        if path.is_relative_to(root) and path.suffix.lower() in {".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg", ".mps"}:
            compiled_graphics.add(path.relative_to(root).as_posix())
    label_inputs = {}
    targets = []
    for path in project_tex_sources(state, render={"source_manifest": manifest}):
        path = Path(path).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            continue
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            continue
        relative = path.relative_to(root).as_posix()
        figures = list(_figure_inputs(text, compiled_graphics))
        for _, _, labels, inputs in figures:
            for label in labels:
                label_inputs.setdefault(label, set()).update(inputs)
        for kind, start, end in _target_spans(path, text):
            for begin, stop in _chunks(text, start, end):
                excerpt = text[begin:stop]
                identity = json.dumps([relative, kind, excerpt], ensure_ascii=False, separators=(",", ":"))
                target_id = "final_" + hashlib.sha256(identity.encode()).hexdigest()[:24]
                targets.append({
                    "id": target_id, "target_id": target_id,
                    "location": {"path": relative, "start_line": text.count("\n", 0, begin) + 1,
                                 "end_line": text.count("\n", 0, stop) + 1,
                                 "start_char": begin, "end_char": stop, "kind": kind},
                    "study_topics": topics(excerpt),
                    "text": excerpt, "sha256": _digest(excerpt.encode()),
                    "source_sha256": _digest(raw),
                })
                if kind == "caption":
                    inputs = {asset for left, right, _, assets in figures if left <= begin < right for asset in assets}
                    if inputs:
                        targets[-1]["figure_inputs"] = sorted(inputs)
    for target in targets:
        refs = re.findall(r"\\(?:[Cc]ref|[Cc]pageref|autoref|pageref|ref)\*?\s*\{([^{}]+)\}", _mask_comments(target["text"]))
        linked = {asset for group in refs for label in group.split(",") for asset in label_inputs.get(label.strip(), ())}
        if linked:
            target["figure_inputs"] = sorted(linked.union(target.get("figure_inputs", ())))
    # IDs describe content, not position. Exact duplicate source passages do not
    # need duplicate review entries; their source locations remain inspectable.
    return list({target["id"]: target for target in targets}.values())


def repeated_revision_wording(current, earlier):
    """Locate old wording that disappeared from a summary but survives elsewhere in the manuscript."""
    from collections import defaultdict

    # Keep character offsets, including for unsegmented Chinese/Japanese text.
    words = re.compile(r"[\u3400-\u9fff]|(?:(?![\u3400-\u9fff])[^\W_])+")
    width = 8
    decimal = re.compile(r"(?<![0-9.])\d+\.\d+(?![0-9.])")
    central = {"abstract", "conclusion", "formal_statement", "title"}

    def group(row):
        location = row.get("location") or {}
        return location.get("path"), location.get("kind")

    def spans(row):
        source = row.get("text") or ""
        masked = _mask_comments(source)
        matches = list(words.finditer(masked))
        values = [m.group().casefold() for m in matches]
        for i in range(len(values) - width + 1):
            yield tuple(values[i:i + width]), matches[i].start(), matches[i + width - 1].end()
        # Authors often rephrase the same numerical comparison. Keep a pair
        # together only in a short passage; a single number has many unrelated uses.
        numbers = list(decimal.finditer(masked))
        for left, right in zip(numbers, numbers[1:]):
            between = masked[left.end():right.start()]
            if len(between) <= 75 and "\n\n" not in between and left.group() != right.group():
                yield ("decimal_pair", left.group(), right.group()), left.start(), right.end()

    current_ids = {r.get("id") for r in current}
    edited = [r for r in earlier if r.get("id") and r["id"] not in current_ids and group(r)[1] in central]
    if not edited:
        return []
    changed = {group(r) for r in edited}
    surviving = defaultdict(set)
    for row in current:
        if group(row) in changed:
            surviving[group(row)].update(key for key, _, _ in spans(row))
    removed = {}
    for row in edited:
        origin = group(row)
        if origin not in surviving:
            continue
        for key, _, _ in spans(row):
            if key not in surviving[origin]:
                removed.setdefault(key, origin)
    # A local correction can also change the identity of a 3,600-character
    # excerpt that still contains another copy of the old claim. Recognize
    # wording already printed at that destination, without flagging new prose.
    prior_by_location = defaultdict(set)
    for row in earlier:
        prior_by_location[group(row)].update(key for key, _, _ in spans(row) if key in removed)
    candidates = []
    for row in current:
        if not row.get("id") or not group(row)[0] or not prior_by_location[group(row)]:
            continue
        best = None
        start = stop = 0
        origin = None
        for key, left, right in spans(row):
            found = removed.get(key)
            if found is None or found == group(row) or key not in prior_by_location[group(row)]:
                origin = None
                continue
            numerical = key[0] == "decimal_pair"
            if numerical or found != origin or left > stop or left < start:
                start = left
            origin, stop = found, right
            if best is None or stop - start > best[1] - best[0]:
                best = start, stop, origin, numerical
        if best:
            left, right, source_group, numerical = best
            loc = row["location"]
            candidates.append((right - left, {"target_id": row["id"], "path": loc["path"],
                "line": (loc.get("start_line") or 1) + row["text"].count("\n", 0, left),
                "quote": row["text"][left:min(right, left + 240)], "revised_in": list(source_group),
                "match_kind": "nearby_decimal_values" if numerical else "repeated_words"}))
    return [item for _, item in sorted(candidates, key=lambda pair: -pair[0])[:6]]


def revision_claim_readback(current_targets: list[dict], previous_targets: list[dict], previous_checks: list[dict]) -> dict:
    """Locate identical wording in the revised manuscript; adjudication still needs evidence."""
    previous = {(row.get("target_id") or row.get("id")): row for row in previous_targets if row.get("sha256")}
    disputed = {row["target_id"]: row for row in previous_checks if row.get("target_id")
                and row.get("status") in {"contradicted", "unverified"}}
    unchanged_disputed, unchanged_statements = [], []
    for target in current_targets:
        identifier = target.get("target_id") or target.get("id")
        if not identifier or not target.get("sha256") or previous.get(identifier, {}).get("sha256") != target["sha256"]:
            continue
        location = target.get("location") or {}
        row = {"target_id": identifier, "location": location, "excerpt": str(target.get("text") or "")[:220]}
        check = disputed.get(identifier)
        if check and check.get("target_sha256") == target["sha256"]:
            unchanged_disputed.append({**row, "prior_status": check["status"],
                                       "prior_rationale": str(check.get("rationale") or "")[:450]})
        if location.get("kind") == "formal_statement":
            unchanged_statements.append(row)
    matched_ids = {row["target_id"] for row in unchanged_disputed}
    unmatched = []
    for identifier, check in disputed.items():
        old = previous.get(identifier)
        if not old or identifier in matched_ids or not old.get("sha256") or check.get("target_sha256") != old["sha256"]:
            continue
        unmatched.append({"target_id": identifier, "prior_location": old.get("location"),
                          "prior_excerpt": str(old.get("text") or "")[:220], "prior_status": check["status"],
                          "prior_rationale": str(check.get("rationale") or "")[:450]})
    return {"unchanged_disputed": unchanged_disputed, "prior_disputed_without_exact_match": unmatched,
            "unchanged_formal_statements": unchanged_statements,
            "scope": "Exact earlier wording in the compiled inputs. A rebuttal or new evidence can support unchanged text; changed wording alone does not resolve an issue."}


def _resolve_source(state: Any, raw: str) -> Path:
    from shared.tools.builtin import _resolve_path
    from core.secrets import is_sensitive_path
    from core.project_workspace import ProjectWorkspaceError

    try:
        path = _resolve_path(state, raw).resolve()
    except ProjectWorkspaceError as exc:
        raise ValueError(str(exc)) from exc
    root = worktree_root(state)
    from core.paths import literature_papers_dir
    papers = literature_papers_dir().resolve()
    denied = is_sensitive_path(path)
    if denied:
        raise ValueError(denied)
    if not ((root is not None and path.is_relative_to(root.resolve())) or path.is_relative_to(papers)):
        raise ValueError("Read a file inside this research project or the Core-authorized read-only paper library")
    if not path.is_file():
        raise ValueError(f"Source file not found: {raw}")
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Large input: use the existing native data reader on selected records")
    return path


def _source_label(state: Any, path: Path) -> str:
    root = worktree_root(state)
    return path.relative_to(root.resolve()).as_posix() if root is not None and path.is_relative_to(root.resolve()) else str(path)


def _review_source(state, requested, metadata):
    """Map the original file name to the bytes captured for this opinion."""
    root = worktree_root(state)
    captured_root = metadata.get("frozen_inputs_root")
    entries = ((metadata.get("source_manifest") or {}).get("files", []) if captured_root
               else metadata.get("source_snapshots", []))
    for row in entries:
        relative = Path(row["path"])
        captured = Path(captured_root) / relative if captured_root else Path(row["snapshot_path"])
        if relative.is_absolute() or ".." in relative.parts:
            continue
        candidates = (relative, captured, root / relative) if root else (relative, captured)
        if Path(requested) in candidates:
            return _resolve_source(state, str(captured)), row["sha256"]
    raise ValueError("No such source in the assigned snapshot; use read_argument_context for its text")


def _read_selector(state: Any, selector: dict | str, role: str, *, review_metadata=None) -> dict:
    from .w_author import source_text

    selector = {"path": selector} if isinstance(selector, str) else dict(selector)
    if review_metadata is None:
        path, expected = _resolve_source(state, selector["path"]), None
    else:
        path, expected = _review_source(state, selector["path"], review_metadata)
    raw = path.read_bytes()
    digest = _digest(raw)
    if review_metadata is not None and digest != expected:
        raise ValueError("Archived source does not match the assigned review snapshot")
    text, extraction = source_text(path, raw=raw)
    start = max(0, int(selector.get("offset") or 0))
    if selector.get("start_line") is not None:
        lines = text.splitlines(keepends=True)
        first = max(1, int(selector["start_line"]))
        last = max(first, int(selector.get("end_line") or first + 119))
        start = sum(map(len, lines[:first - 1]))
        requested_end = sum(map(len, lines[:last]))
    else:
        requested_end = len(text)
    budget = max(1000, min(int(selector.get("max_chars") or 18000), 60000))
    end = min(len(text), requested_end, start + budget)
    state.files_read.add(str(path))
    relative = _source_label(state, path)
    # Evidence is bound for review, never made a compilation input merely by
    # reading it. Keep derived calculations distinct in the returned context.
    if role in {"evidence", "calculation"}:
        key = "writing_evidence_paths" if role == "evidence" else "writing_calculation_paths"
        consulted = state.hook_state.setdefault(key, [])
        if relative not in consulted:
            consulted.append(relative)
    item = {"path": relative, "role": role, "sha256": digest, "extraction": extraction,
            "content": text[start:end], "offset": start, "total_chars": len(text),
            "next_offset": end if end < requested_end else None, "truncated": end < requested_end,
            "source_kind": "unclassified_source" if role == "evidence" else role,
            "note": "An excerpt/previous calculation is input for checking, not independent verification."}
    from shared.lib.source_text import source_observation
    item["_source_observations"] = [{**source_observation(path=path,
        sha256=hashlib.sha256(raw).hexdigest(), extraction=extraction,
        offset=start, content=text[start:end], total_chars=len(text)), "role": role}]
    return item


def read_claim_context(state: Any, *, question: str = "", targets: list | None = None,
                       evidence: list | None = None, calculations: list | None = None,
                       include_argument: bool = True) -> dict:
    """Return real current prose beside its real sources and saved results."""
    from shared.lib.external_content import frame_payload

    selected = {"targets": targets or [], "evidence": evidence or [], "calculations": calculations or []}
    if sum(map(len, selected.values())) > 18:
        return {"status": "error", "error": "Read at most 18 selected files per call; continue with the next group."}
    result = {"status": "success", "question": question, "targets": [], "evidence": [], "calculations": [],
              "reading_errors": [], "context_budget_chars": 140000}
    remaining = 140000
    reviewer = state.node_type == "_reviewer"
    record = None
    default_targets = []
    if reviewer:
        from .w_argument_context import frozen_review_subject

        try:
            record, _, _, result["subject"] = frozen_review_subject(state)
            if not targets:
                metadata = record.get("metadata") or {}
                request = metadata.get("review_request") or {}
                assigned = set(request.get("requested_target_ids") or [])
                text = record["content"].replace("\r\n", "\n")
                for row in metadata.get("final_claim_targets", []):
                    if request.get("kind") == "focused" and row["id"] not in assigned:
                        continue
                    passage = row["text"]
                    if (passage and _digest(passage.encode()) == row.get("sha256")
                            and passage.replace("\r\n", "\n") in text):
                        default_targets.append(row)
                    else:
                        result["reading_errors"].append({"collection": "targets", "target_id": row["id"],
                            "error": "Indexed passage does not match the frozen manuscript"})
        except (ValueError, OSError, KeyError, TypeError) as exc:
            result["reading_errors"].append({"collection": "targets", "error": str(exc)})
    elif not targets:
        default_targets = build_final_claim_targets(state)
    for target in default_targets:
        if len(target["text"]) > remaining:
            result.setdefault("remaining_target_ids", []).append(target["id"])
            continue
        result["targets"].append(target)
        remaining -= len(target["text"])
    for collection, role in (("targets", "manuscript"), ("evidence", "evidence"), ("calculations", "calculation")):
        if reviewer and role == "manuscript" and record is None:
            continue
        for selector in selected[collection]:
            if remaining < 1000:
                result.setdefault("remaining_selectors", []).append({"collection": collection, "selector": selector})
                continue
            try:
                choice = {"path": selector} if isinstance(selector, str) else dict(selector)
                choice["max_chars"] = min(int(choice.get("max_chars") or 18000), remaining)
                review_metadata = (record.get("metadata") or {}) if reviewer and role == "manuscript" else None
                item = _read_selector(state, choice, role, review_metadata=review_metadata)
                remaining -= len(item["content"])
                result[collection].append(item)
            except (ValueError, KeyError, TypeError, OSError, UnicodeError) as exc:
                result["reading_errors"].append({"collection": collection, "selector": selector,
                                                 "error": f"{type(exc).__name__}: {exc}"})
    from .w_comparison_evidence import claim_comparisons
    comparisons = claim_comparisons(state)
    if comparisons:
        result["numerical_comparisons"] = comparisons
    argument = paper_dir(state) / "argument.md"
    if not reviewer and include_argument and argument.is_file() and remaining >= 1000:
        try:
            result["working_argument"] = _read_selector(state, {"path": str(argument),
                                                         "max_chars": min(18000, remaining)}, "working_memory")
        except (ValueError, OSError, UnicodeError) as exc:
            result["reading_errors"].append({"path": str(argument), "error": str(exc)})
    state.hook_state["writing_active_claim_context"] = {
        "question": question, "selectors": selected,
        "target_ids": [item.get("id") for item in result["targets"] if item.get("id")],
        "target_locations": [item["location"] for item in result["targets"] if item.get("location")],
        "files": [{"path": item["path"], "sha256": item.get("sha256"), "role": item.get("role"),
                   "offset": item.get("offset", 0)}
                  for group in ("targets", "evidence", "calculations") for item in result[group] if "path" in item],
    }
    state.append_transcript("writing_claim_context_read", question=question,
                            target_ids=state.hook_state["writing_active_claim_context"]["target_ids"],
                            files=state.hook_state["writing_active_claim_context"]["files"],
                            reading_errors=len(result["reading_errors"]))
    # Runtime observations describe the actual read, never a JSON object inside
    # the source body or fields supplied by the caller's selector.
    result["_source_observations"] = [
        {**observation, "content_path": f"{group}.{index}.content"}
        for group in ("targets", "evidence", "calculations")
        for index, item in enumerate(result[group])
        for observation in item.get("_source_observations") or []]
    result["note"] = ("Compare the actual final sentence, definition, units, denominator, comparison set and inference "
                      "with these sources/calculations. Inspect source figures as pixels when the claim is graphical. "
                      "A source manuscript can contain errors; missing material is not a negative study result. "
                      "Follow next_offset/remaining selectors; this tool neither approves claims nor calls a model.")
    return frame_payload(result, via="resources", source="current manuscript and selected project sources")
