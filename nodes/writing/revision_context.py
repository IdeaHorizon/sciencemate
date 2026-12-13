"""Read the author's present manuscript against the assigned opinion and earlier source."""
from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import zipfile

from core.artifact_provenance import true_producer
from core.review_observations import review_observations
from core.review_revision import _record, native_critique
from core.secrets import is_sensitive_path
from .tools.w_claims import _mask_comments, _target_spans, revision_claim_readback
from .tools.w_common import read_json, worktree_root


def _opinion(state, inputs, work):
    delta = inputs.get("writing_revision_delta") or inputs
    action = delta.get("revision_action") if isinstance(delta, dict) else None
    action = action if isinstance(action, dict) else {}
    stage_review = (work.get("final_scientific_read") if work.get("stage") in {"final_repair", "verify_repair"}
                    else work.get("scientific_read")) or {}
    identifier = action.get("critique_id") or stage_review.get("critique_artifact_id")
    if not identifier:
        return {}, {}, {}
    try:
        record, opinion = native_critique(state, identifier, action.get("version") if action else None,
                                          allow_project_manuscript=True)
        stamp = opinion["review_subject"]
        subject = _record(state, stamp["artifact_id"], stamp["version"])
        if true_producer(subject) != ("writing", state.run_id):
            raise ValueError("Reviewed manuscript belongs to another author")
        view = review_observations({**opinion, "critique_artifact_id": identifier})
        return {"critique": identifier, "version": record["version"], "subject": stamp,
                "findings": view["findings"], "finding_count": view["finding_count"],
                "unassessed_previous_count": view["concern_index"].get("unassessed_previous_count", 0)}, subject, opinion
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return {"critique": identifier, "observation_error": str(exc)}, {}, {}


def _local(root, path):
    target = (root / path).resolve()
    return target if target.is_relative_to(root) and not is_sensitive_path(target) else None


def _original_dirs(root, spec, inputs):
    plan = inputs.get("writing_work") if isinstance(inputs.get("writing_work"), dict) else {}
    explicit = ([spec["imported_from"]] if spec.get("imported_from") else [])
    selected = [*explicit, *(plan.get("material_paths") or [])]
    dirs = []
    for name in selected:
        if not isinstance(name, str):
            continue
        path = _local(root, name)
        if (path and path.is_dir() and path != Path(spec["root"]) and path not in dirs
                and _local(path, spec["main_tex"]) and (path / spec["main_tex"]).is_file()):
            dirs.append(path)
    return dirs


def _imported_zip_sources(root, spec, targets):
    if spec.get("import_kind") != "zip" or not spec.get("imported_from"):
        return {}
    path = _local(root, spec["imported_from"])
    if not path or not path.is_file():
        return {}
    from .tools.w_project import _archive_entries
    sources = {}
    try:
        archive, entries = _archive_entries(path)
        with archive:
            if expected := spec.get("imported_source_sha256"):
                from core.review_reuse import _file_hash
                if _file_hash(path) != expected.removeprefix("sha256:"):
                    return {}
            names = {Path(i.filename): i for i in entries if not i.is_dir()}
            entry = Path(spec["main_tex"])
            entries = [member for member in names if member.parts[-len(entry.parts):] == entry.parts]
            if len(entries) != 1:
                return {}
            wrapper = entries[0].parents[len(entry.parts) - 1]
            for name in {t["location"]["path"] for t in targets}:
                member = wrapper / (root / name).relative_to(spec["root"])
                info = names.get(member)
                if info and info.file_size <= 4 * 1024 * 1024:
                    raw = archive.read(info)
                    sources[name] = (raw.decode("utf-8-sig"), hashlib.sha256(raw).hexdigest(),
                                     f"{path.relative_to(root)}!/{member}")
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile):
        pass
    return sources


def _source_text(root, path, expected=None):
    path = _local(root, path)
    try:
        if not path or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            return None
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
    except (OSError, UnicodeError):
        return None
    digest = hashlib.sha256(raw).hexdigest()
    if expected and digest != expected.removeprefix("sha256:"):
        return None
    return text, digest, path.relative_to(root).as_posix()


def _captions(path, text):
    return [text[a:b] for kind, a, b in _target_spans(path, text) if kind == "caption"]


def _table_rows(text):
    # Show literal, single-line numeric cells, including repeats. No claim about
    # macro-generated tables or methods follows from matching these source bytes.
    return [line.strip() for line in _mask_comments(text).splitlines()
            if re.search(r"(?<!\\)&", line) and re.search(r"\\\\\s*$", line) and re.search(r"(?:^|&)\s*[$({\[]*[-+−]?\d", line)]


def _displays(path, text):
    groups = defaultdict(list)
    floats = list(re.finditer(r"\\begin\{(figure\*?|table\*?)\}(.*?)\\end\{\1\}", _mask_comments(text), re.S))
    for kind, start, end in _target_spans(path, text):
        if kind in {"caption", "table"}:
            container = next((m[2] for m in floats if m.start() <= start < m.end()), text[start:end])
            labels = set(re.findall(r"\\label\s*\{([^{}]+)\}", container))
            groups[kind].append((start, text[start:end], labels))
    return groups


def _observations(path, current, previous, figure_inputs, *, earlier_file):
    """Path/label pairs are navigation. Ambiguous old display order stays unknown."""
    text, _, name = current
    old, _, old_name = previous
    current_groups, old_groups = _displays(path, text), _displays(path, old)
    for kind, items in current_groups.items():
        before = old_groups[kind]
        for start, content, labels in items:
            matches = [prior for _, prior, _ in before if content == prior]
            # A single corresponding table/caption in a source file can change its
            # wording. For multiple changed displays require a unique printed label.
            if not matches and len(items) == len(before) == 1:
                matches = [before[0][1]]
            if not matches:
                matches = [prior for _, prior, old_labels in before if labels.intersection(old_labels)]
            prior = matches[0] if len(matches) == 1 else None
            row = {"kind": kind, "path": name, "line": text.count("\n", 0, start) + 1,
                   "earlier_path": old_name, "comparison": "same_text" if content == prior else
                   "changed_text" if prior is not None else "no_unique_earlier_display",
                   "excerpt": _excerpt(content, 430)}
            if prior is not None and old.count(prior) == 1 and earlier_file:
                row["earlier_line"] = old.count("\n", 0, old.index(prior)) + 1
            if kind == "caption" and prior is not None and prior != content:
                row["earlier_excerpt"] = _excerpt(prior, 360)
            if labels:
                row["labels"] = sorted(labels)
            if kind == "table" and prior is not None:
                rows, old_rows = _table_rows(content), _table_rows(prior)
                shared = Counter(rows) & Counter(old_rows)
                if shared:
                    row.update(identical_numeric_lines=shared.total(), current_numeric_lines=len(rows),
                               earlier_numeric_lines=len(old_rows), example_line=next(iter(shared))[:230],
                               earlier_caption=" ".join(_captions(path, prior))[:410],
                               current_caption=" ".join(_captions(path, content))[:410])
            if kind == "caption" and (assets := figure_inputs.get(start)):
                row["figure_inputs"] = assets
            yield row
    # Find preserved paragraphs even inside otherwise rewritten files. Rank them
    # for reading by terms in the actual findings; the score is never a verdict.
    for match in re.finditer(r"\S.*?(?=\n\s*\n|\Z)", text, re.S):
        paragraph = match.group().strip()
        if (len(paragraph) < 60 or paragraph not in old or r"\caption" in paragraph
                or r"\begin{tabular" in paragraph or r"\documentclass" in paragraph
                or not re.search(r"[^\W\d_]{3,}\s+[^\W\d_]{2,}|[\u3400-\u9fff]{3}", paragraph)):
            continue
        yield {"kind": "preserved_passage", "path": name, "line": text.count("\n", 0, match.start()) + 1,
               "earlier_path": old_name, "comparison": "same_text", "excerpt": paragraph[:420]}


def _frozen_passages(targets):
    """Join overlapping exact excerpts from one reviewed file, keeping gaps separate."""
    fragments = []
    end = -1
    for row in sorted(targets, key=lambda r: r["location"]["start_char"]):
        text = row["text"]
        start = row["location"]["start_char"]
        if hashlib.sha256(text.encode()).hexdigest() != row["sha256"].removeprefix("sha256:"):
            continue
        if start > end:
            fragments.append("\n\n")
        if start + len(text) > end:
            fragments.append(text[max(0, end - start):])
            end = start + len(text)
    return "".join(fragments)


def _excerpt(text, limit):
    if len(text) <= limit:
        return text
    half = (limit - 3) // 2
    return text[:half] + " … " + text[-half:]


def _evidence_excerpt(root, ref):
    path = ref.get("path")
    if not isinstance(path, str):
        return {k: ref[k] for k in ("artifact_id", "version", "content_hash", "location") if k in ref}
    item = {k: ref[k] for k in ("path", "sha256", "location") if k in ref}
    if Path(path).suffix.casefold() not in {".txt", ".md", ".tex", ".csv", ".tsv", ".py", ".json"}:
        return item
    source = _source_text(root, path, ref.get("sha256"))
    if source:
        content, digest, name = source
        opening = content[:340]
        item.update(path=name, sha256=digest, start_line=1, end_line=len(opening.splitlines()), opening=opening)
    else:
        item["current_read"] = "unavailable or changed"
    return item


def _artwork(root, spec, directories, metadata, paths):
    from core.review_reuse import _file_hash
    recorded = {f["path"]: f.get("sha256") for f in (metadata.get("source_manifest") or {}).get("files") or []
                if isinstance(f, dict) and f.get("path")}
    result = {}
    for name in paths:
        path = _local(root, name)
        if not path or not path.is_file():
            continue
        try:
            if path.stat().st_size > 4 * 1024 * 1024:
                result[name] = {"path": name, "current_read": "large artwork; compare the linked file directly"}
                continue
            current = _file_hash(path)
            earlier = recorded.get(name)
            origin = "reviewed source manifest"
            if not earlier and path.is_relative_to(spec["root"]):
                relative = path.relative_to(spec["root"])
                for directory in directories:
                    source = _local(directory, relative)
                    if source and source.is_file() and source.stat().st_size <= 4 * 1024 * 1024:
                        earlier, origin = _file_hash(source), source.relative_to(root).as_posix()
                        break
            result[name] = {"path": name, "sha256": current}
            if earlier:
                result[name].update(earlier=origin, same_bytes=(current == earlier.removeprefix("sha256:")))
        except (ValueError, OSError):
            continue
    return result


def _rank(row, terms):
    text = " ".join(str(row.get(k) or "") for k in ("path", "excerpt", "current_caption")).casefold()
    return (-int(bool(row.get("identical_numeric_lines") and row.get("current_caption") != row.get("earlier_caption"))),
            -len(terms.intersection(re.findall(r"[\w-]{4,}", text))), row["path"], row["line"])


def _assigned_assessments(answers):
    """Reserve the existing revision view for the assessments selected for this assignment."""
    result = []
    for a in answers:
        text = a.get("finding") or a["reasoning_excerpt"]
        implications = [str(item) for item in a["manuscript_implications"]]
        body_limit = 8192 // len(answers)
        impact_budget = 4096 // len(answers)
        quoted = implications
        if sum(map(len, implications)) > impact_budget:
            per_item = impact_budget // len(implications)
            quoted = [_excerpt(item, per_item) for item in implications] if per_item >= 32 else []
        result.append({
            "id": a["artifact_id"], "version": a["version"], "content_hash": a["content_hash"],
            "analysis_run_id": a["analysis_run_id"], "assignment": a["assignment"], "disposition": a["reported_disposition"],
            **({"user_question": a["user_question"]} if a.get("user_question") else {}),
            "reasoning": _excerpt(text, body_limit) if body_limit >= 32 else "",
            "reasoning_truncated": (not a.get("finding") and a["reasoning_truncated"]) or len(text) > body_limit or body_limit < 32,
            "implications": quoted, "implication_count": len(implications),
            "implications_truncated": quoted != implications,
            "read": {"artifact_id": a["artifact_id"], "version": a["version"]},
        })
    return result


def author_revision_context(state, targets, spec, *, offset=None, expected_revision="", answers=None):
    inputs = state.hook_state.get("node_inputs") or {}
    work = read_json(state.root / "writing_execution.json") or {}
    root = worktree_root(state)
    if root is None or state.node_type != "writing":
        return {}
    root = root.resolve()
    directories = _original_dirs(root, spec, inputs)
    review, subject, opinion = _opinion(state, inputs, work)
    zipped = _imported_zip_sources(root, spec, targets)
    from shared.lib.scientific_assessments import for_author_revision
    if answers is None:
        answers = for_author_revision(state)
    assigned = [answer for answer in answers if answer.get("assignment")]
    relevant = assigned or answers[-2:]
    if not directories and not review and not zipped and not assigned and not any(a.get("direction_choice") or a.get("finding") for a in relevant):
        return {}
    metadata = subject.get("metadata") or {}
    snapshots = {f["path"]: f for f in (metadata.get("delivery_snapshot") or {}).get("source_files") or []
                 if isinstance(f, dict) and f.get("path") and f.get("snapshot_path") and f.get("sha256")}
    assessments = [{"id": a["artifact_id"], "version": a["version"], "disposition": a["reported_disposition"],
                    "reasoning": a.get("finding") or a["reasoning_excerpt"][:750], "implications": [str(i)[:300] for i in a["manuscript_implications"][:5]],
                    **({"user_question": a["user_question"]} if a.get("user_question") else {}),
                    "evidence": a["evidence_observations"][:5],
                    **({"author_declared_provisional": True} if a.get("author_declared_provisional") else {}),
                    **({"direction_choice": a["direction_choice"], "read": {"artifact_id": a["artifact_id"], "version": a["version"]}}
                       if a.get("direction_choice") else {})} for a in relevant]
    evidence_refs = [ref for a in relevant for ref in a.get("evidence_observations") or [] if isinstance(ref, dict)]
    concerns = [row for row in opinion.get("concerns") or [] if isinstance(row, dict)]
    cited = [ref for row in sorted(concerns, key=lambda row: row.get("unassessed_in_current_review") is True)
             for ref in row.get("references") or [] if isinstance(ref, dict)]
    plan = inputs.get("writing_work") if isinstance(inputs.get("writing_work"), dict) else {}
    assigned_paths = plan.get("material_paths") or []
    evidence_refs += [*cited, *[{"path": path} for path in assigned_paths if isinstance(path, str)
                                and Path(path).suffix.casefold() in {".md", ".csv", ".tsv", ".py", ".json"}]]
    evidence = []
    seen_refs = set()
    for ref in evidence_refs:
        if not (ref.get("path") or ref.get("artifact_id")):
            continue
        key = (ref.get("path") or ref.get("artifact_id"), ref.get("sha256"))
        if key not in seen_refs:
            seen_refs.add(key)
            evidence.append(_evidence_excerpt(root, ref))
        if len(evidence) == 4:
            break
    findings = review.get("findings") or []
    current_findings = [row for row in findings if not row.get("unassessed_in_current_review")]
    terms = set(re.findall(r"[\w-]{4,}", json.dumps([current_findings or findings, assessments], ensure_ascii=False).casefold()))
    by_path = defaultdict(list)
    for target in targets:
        by_path[target["location"]["path"]].append(target)
    rows, compared = [], []
    old_targets = metadata.get("final_claim_targets") or []
    previous_by_path = defaultdict(list)
    for item in old_targets:
        if isinstance(item.get("location", {}).get("start_char"), int) and item.get("text") and item.get("sha256"):
            previous_by_path[item["location"]["path"]].append(item)
    for name, members in by_path.items():
        path = Path(name)
        current = _source_text(root, path, members[0].get("source_sha256"))
        if current is None:
            continue
        earlier = []
        frozen_locator = None
        snap = snapshots.get(name)
        if snap and (previous := _source_text(root, snap["snapshot_path"], snap["sha256"])):
            earlier.append(previous)
        if not earlier and previous_by_path.get(name):
            frozen = _frozen_passages(previous_by_path[name])
            if frozen:
                frozen_locator = f"{subject['id']}@{subject['version']}:{name}"
                earlier.append((frozen, hashlib.sha256(frozen.encode()).hexdigest(), frozen_locator))
        relative = (root / path).resolve().relative_to(Path(spec["root"]))
        if name in zipped:
            earlier.append(zipped[name])
        for directory in directories:
            prior_path = _local(directory, relative)
            previous = _source_text(root, prior_path) if prior_path else None
            if previous and not any(p[1] == previous[1] for p in earlier):
                earlier.append(previous)
        figure_inputs = {r["location"]["start_char"]: r["figure_inputs"] for r in members if r.get("figure_inputs")}
        for previous in earlier:
            compared.append((name, current[1], previous[2], previous[1]))
            rows.extend(_observations(path, current, previous, figure_inputs, earlier_file=(previous[2] != frozen_locator)))
    earlier = revision_claim_readback(targets, old_targets, opinion.get("final_claim_checks") or [])
    for row in earlier["unchanged_disputed"]:
        rows.append({"kind": "reviewed_passage", "path": row["location"]["path"], "line": row["location"]["start_line"],
                     **{k: row[k] for k in ("target_id", "prior_status", "prior_rationale", "excerpt")}})
    paths = {asset for row in rows for asset in row.get("figure_inputs") or []}
    art = _artwork(root, spec, directories, metadata, paths)
    for row in rows:
        if row.get("figure_inputs"):
            row["artwork"] = [art.get(path, {"path": path, "current_read": "unavailable"}) for path in row["figure_inputs"]]
    rows.sort(key=lambda row: _rank(row, terms))
    # Let the author read what the current manuscript actually says at the
    # other ends of the argument, including passages untouched by a local edit.
    current_passages = {}
    if any(a.get("finding") for a in relevant):
        for target in targets:
            location = target["location"]
            kind = location["kind"]
            if kind in {"abstract", "formal_statement", "result_or_interpretation", "table", "caption", "conclusion"} and kind not in current_passages:
                current_passages[kind] = {"kind": kind, "path": location["path"], "line": location["start_line"],
                                          "excerpt": _excerpt(target["text"], 240), "target_id": target["id"]}
    if not rows and not review and not assigned and not current_passages:
        return {}
    comparison_inputs = [compared, review, assessments, evidence, rows, list(current_passages.values())]
    if assigned:
        comparison_inputs.append([(a["artifact_id"], a["version"], a["content_hash"]) for a in assigned])
    revision = hashlib.sha256(json.dumps(comparison_inputs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if expected_revision and expected_revision != revision:
        return {"status": "changed", "revision": revision, "note": "Revision inputs changed; restart at revision_offset=0."}
    if offset is None:
        # Keep different kinds of reader-facing claims in the small automatic view.
        visible = []
        for kind, limit in (("reviewed_passage", 1), ("table", 2), ("figure", 2), ("preserved_passage", 2)):
            seen = set()
            for row in rows:
                category = "figure" if row.get("figure_inputs") else row["kind"]
                location = (row["path"], row["line"])
                if category == kind and location not in seen:
                    seen.add(location)
                    visible.append(row)
                if len(seen) == limit:
                    break
        short = []
        for row in visible:
            item = {k: row[k] for k in ("kind", "path", "line", "comparison", "earlier_path", "earlier_line",
                    "identical_numeric_lines", "current_numeric_lines", "prior_status") if k in row}
            if row.get("current_caption"):
                for key in ("current_caption", "earlier_caption", "example_line"):
                    item[key] = _excerpt(row[key], 180)
            else:
                item["excerpt"] = _excerpt(row["excerpt"], 235)
            if row.get("artwork"):
                item["artwork"] = [{k: a[k] for k in ("path", "same_bytes") if k in a} for a in row["artwork"][:3]]
            if row.get("prior_rationale"):
                item["prior_rationale"] = _excerpt(row["prior_rationale"], 170)
            short.append(item)
        visible = short
        evidence = [{k: _excerpt(ref[k], 160) if k == "opening" else ref[k] for k in
                     ("path", "location", "artifact_id", "start_line", "end_line", "opening", "current_read") if k in ref}
                    for ref in evidence[:3]]
        if review.get("findings"):
            review = {**review, "findings": [
                {**{k: f[k] for k in ("field", "index", "concern_id", "target_id", "severity", "status",
                                       "disposition", "revision_disposition", "unassessed_in_current_review") if k in f},
                 **{k: _excerpt(str(f[k]), 200) for k in ("title", "text", "rationale", "location") if f.get(k)}}
                for f in review["findings"]]}
        assessments = [{**{k: a[k] for k in ("id", "version", "disposition")},
                        "reasoning": _excerpt(a["reasoning"], 330),
                        "implications": [_excerpt(i, 175) for i in a["implications"][:2]]} for a in assessments]
    else:
        visible = rows[offset:offset + 8]
    if assigned:
        assessments = _assigned_assessments(assigned)
    return {"revision": revision, "comparison_count": len(rows), "passages": visible,
            **({"current_manuscript_passages": list(current_passages.values())} if current_passages else {}),
            "next_revision_offset": (0 if len(rows) > len(visible) else None) if offset is None else
                                    (offset + len(visible) if offset + len(visible) < len(rows) else None),
            "review": review, "assessments": assessments, "evidence": evidence, "source_pairs": len(compared),
            "action": "Revisit these source passages and artwork against the original data, method and analysis. "
                      "Check table values and error provenance together with their captions. Keep supported carryovers. "
                      "These literal comparisons locate possible consequences, including in unchanged files. "
                      "For more use read_argument_context(revision_offset=0) and read_claim_context with these paths and lines."}
