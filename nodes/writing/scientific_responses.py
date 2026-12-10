"""Author arguments against an explicitly assigned versioned scientific judgment."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from core.conversation_store import write_snapshot
from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
from core.secrets import is_sensitive_path, redact


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _pin(answer):
    return {key: answer[key] for key in ("artifact_id", "version", "content_hash")}


def _passage(state, reference, manifest, *, manuscript):
    """Bind an actual UTF-8 excerpt, reporting ambiguity and never substituting head for a version."""
    if not isinstance(reference, dict):
        raise ValueError("Expected a path and exact quote")
    name, quote = reference.get("path"), reference.get("quote")
    if not isinstance(name, str) or not name or not isinstance(quote, str) or not quote.strip():
        raise ValueError("Both the path and a nonempty exact quote are needed")
    from .tools.w_common import manuscript_dir, paper_dir, worktree_root
    root = (worktree_root(state) or paper_dir(state).parent).resolve()
    path = resolve_tool_path(state, str(root / name), write=False)
    if not path.is_relative_to(root) or is_sensitive_path(path):
        raise ValueError("Passage is outside the readable project")
    local = path.relative_to(root).as_posix()
    expected = None
    if manuscript:
        expected = next((row.get("sha256") for row in manifest.get("files", [])
                         if row.get("path") == local), None)
        if not expected or not path.is_relative_to(manuscript_dir(state).resolve()) or path.suffix.lower() != ".tex":
            raise ValueError("Passage is outside this manuscript source manifest")
    if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError("Reference is not a readable text file within the 16 MiB observation limit")
    raw = path.read_bytes()
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if expected and digest != expected:
        raise ValueError("Manuscript file differs from its source manifest")
    source = raw.decode("utf-8-sig")
    offset = source.find(quote)
    line = reference.get("line")
    if line is not None:
        if type(line) is not int or line < 1:
            raise ValueError("Line must be a positive one-based integer")
        lines = source.splitlines(keepends=True)
        if line > len(lines):
            raise ValueError("Line is outside the file")
        start = sum(map(len, lines[:line - 1]))
        offset = source.find(quote, start)
        if offset < 0 or offset >= start + len(lines[line - 1]):
            raise ValueError("Quote does not start on the specified line")
        if 0 <= source.find(quote, offset + 1) < start + len(lines[line - 1]):
            raise ValueError("Quote is ambiguous on this line; give a longer quote")
    elif offset >= 0 and source.find(quote, offset + 1) >= 0:
        raise ValueError("Quote is ambiguous; give its start line or a longer quote")
    if offset < 0:
        raise ValueError("The exact quote is absent from these file bytes")
    return {"path": local, "file_sha256": digest, "quote": quote, "start_char": offset,
            "line": source.count("\n", 0, offset) + 1,
            "end_line": source.count("\n", 0, offset + len(quote) - 1) + 1}


def _response(state, pin, manifest, supplied):
    row = {**pin, "source_revision": manifest["revision"], "response_status": "unassessed"}
    action = supplied.get("action")
    argument = supplied.get("reasoning")
    if action not in {"revised", "no_change", "partly_addressed", "unresolved"} or not isinstance(argument, str) or not argument.strip():
        return {**row, "binding_errors": ["Give an action and the author's scientific reasoning."]}
    row.update(reported_action=action, reasoning=argument)
    errors = []
    for key in ("passages", "evidence"):
        members = supplied.get(key, [])
        row[key] = []
        if not isinstance(members, list):
            errors.append(f"{key}: expected a list")
            continue
        for reference in members:
            try:
                row[key].append(_passage(state, reference, manifest, manuscript=(key == "passages")))
            except (OSError, ValueError, TypeError, ProjectWorkspaceError) as exc:
                errors.append(f"{key}: {exc}")
    if not row["passages"] or not row["evidence"]:
        errors.append("A current manuscript passage and a source or derivation passage are needed to locate the argument.")
    elif not any((e["path"], e["start_char"], e["quote"]) not in
                 {(p["path"], p["start_char"], p["quote"]) for p in row["passages"]} for e in row["evidence"]):
        errors.append("The cited evidence only repeats the manuscript claim.")
    if errors:
        row["binding_errors"] = errors
    else:
        row["response_status"] = "located_author_argument"
    return row


def _archive(state):
    return Path(state.root) / "scientific_author_responses"


def _observed_reply(state, manifest, base, supplied, project_revision):
    from .tools.w_common import read_json
    archive = _archive(state)
    identity = {**_pin(base), "author_project_revision": project_revision}
    pointer = archive / "bindings" / (_digest(identity) + ".json")
    coverage = {**base, "response_status": "unassessed"}
    if supplied is not None:
        row = {**_response(state, _pin(base), manifest, supplied), **identity,
               "dependency_mode": manifest.get("dependency_mode")}
        path = archive / (_digest(row) + ".json")
        if path.exists():
            if read_json(path) != redact(row):
                raise ValueError("Existing private author record differs from the argument being deposited")
        else:
            write_snapshot(path, row)
        binding = {"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        write_snapshot(pointer, binding)
    else:
        binding = read_json(pointer)
        if binding is None:
            return coverage
    name = binding["name"]
    if Path(name).name != name or not name.endswith(".json"):
        raise ValueError("Invalid private author record address")
    path = archive / name
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != binding["sha256"]:
        raise ValueError("Private author record bytes differ from their binding")
    record = json.loads(raw)
    if any(record.get(k) != v for k, v in identity.items()):
        raise ValueError("Author response belongs to another manuscript or assessment version")
    locations, stale = [], []
    if (record["source_revision"] != manifest["revision"] and "review_source_tree" not in
            (record.get("dependency_mode"), manifest.get("dependency_mode"))):
        stale.append("Compilation inputs changed since the author responded.")
    for field in ("evidence", "passages"):
        for ref in record.get(field, []):
            try:
                now = _passage(state, ref, manifest, manuscript=(field == "passages"))
                if now["file_sha256"] != ref["file_sha256"] or now["start_char"] != ref["start_char"]:
                    raise ValueError("reference file changed since the author's argument")
                if field == "passages":
                    locations.append({k: now[k] for k in ("path", "line", "end_line", "file_sha256")})
            except (OSError, TypeError, ValueError, ProjectWorkspaceError) as exc:
                stale.append(f"{field}: {exc}")
    coverage.update(response_status=("unassessed" if stale else record["response_status"]),
                    reported_action=record.get("reported_action"), locations=locations,
                    response_source_revision=record["source_revision"], author_project_revision=project_revision,
                    author_record={"path": str(path), "sha256": binding["sha256"]})
    if problems := (record.get("binding_errors", []) + stale):
        coverage["binding_errors"] = problems
    return coverage


def observations(state, assessments, manifest, supplied=None):
    """Record or recover only this author's argument on these scientific and manuscript bytes."""
    rows, unused = [], list(supplied) if isinstance(supplied, list) else []
    assigned = [answer for answer in assessments if answer.get("assignment")]
    project_revision = None
    if assigned and (unused or (_archive(state) / "bindings").is_dir()):
        from .tools.w_project import review_source_manifest
        # The conservative editable project has the same identity across a source-only export and its later build.
        project_revision = (manifest if manifest.get("dependency_mode") == "review_source_tree"
                            else review_source_manifest(state))["revision"]
    for answer in assigned:
        pin = _pin(answer)
        base = {**pin, "source_revision": manifest["revision"]}
        candidates = [item for item in unused if isinstance(item, dict)
                      and item.get("artifact_id") == pin["artifact_id"] and type(item.get("version")) is int
                      and item["version"] == pin["version"] and item.get("content_hash", pin["content_hash"]) == pin["content_hash"]]
        reply = None
        if len(candidates) == 1:
            reply = candidates[0]
            unused.remove(reply)
        try:
            row = (_observed_reply(state, manifest, base, reply, project_revision) if project_revision else
                   {**base, "response_status": "unassessed"})
        except (OSError, ValueError, TypeError, KeyError) as exc:
            row = {**base, "response_status": "unassessed", "binding_errors": [f"Author record unavailable: {exc}"]}
        # A retained claim with no manuscript implications has no corrective work to chase.
        if answer["assignment"] == "current_author_consultation":
            row["current_author_consultation"] = True
        row["manuscript_question_opened"] = bool(answer.get("manuscript_implications") or
                                               answer.get("reported_disposition") in {"revise", "unresolved"})
        rows.append(row)
    return rows, len(unused)


def current_observations(state, manifest):
    from shared.lib.scientific_assessments import for_author_revision

    if not manifest.get("revision"):
        return []
    rows, _ = observations(state, for_author_revision(state), manifest)
    return rows


def closing_opportunity(state, rows, *, finishing=True):
    """Offer the author one reply per unresolved assignment, regardless of subsequent edits."""
    from .tools.w_common import read_json
    stage = (state.hook_state.get("_node_work_segment") or {}).get("stage", "").split(":")[0]
    if stage and stage not in {"author_followup", "author_revision", "final_repair"}:
        return []
    missing = [row for row in rows if row.get("manuscript_question_opened") and row["response_status"] == "unassessed"
               and row.get("reported_action") != "unresolved"
               and not (finishing and row.get("current_author_consultation"))]
    if not missing:
        return []
    archive = _archive(state)
    path = archive / "offered.json"
    offered = read_json(path) or {}
    new = [row for row in missing if _digest(_pin(row)) not in offered]
    if new:
        offered.update({_digest(_pin(row)): True for row in new})
        write_snapshot(path, offered)
    return [_pin(row) for row in new]


def reviewer_navigation(rows):
    """An independent reader sees scope and coverage, never a proposed interpretation or answer."""
    return [{"assessment_content_hash": r["content_hash"], "assessment_version": r["version"],
             "author_response_recorded": bool(r.get("author_record")), "author_argument_located": r["response_status"] == "located_author_argument",
             "author_reports_open_question": r.get("reported_action") in {"unresolved", "partly_addressed"},
             "manuscript_locations": [{k: loc[k] for k in ("path", "line", "end_line")}
                                      for loc in r.get("locations", [])]} for r in rows]


def changed_review_navigation(state, render, revision_context):
    """Use an authenticated earlier manuscript, including a coordinator's separately signed review."""
    from core.review_revision import _record
    from .agent_loop import _followup_opinion

    rows = current_observations(state, render["source_manifest"])
    if not rows:
        return []
    subject = ((revision_context or {}).get("prior_critique") or {}).get("review_subject")
    if not subject:
        inputs = state.hook_state.get("node_inputs") or {}
        action = (inputs.get("writing_revision_delta") or inputs).get("revision_action")
        opinion = _followup_opinion(state, action) if action else None
        subject = (opinion or {}).get("review_subject")
    if not subject:
        return []
    try:
        previous = _record(state, subject["artifact_id"], subject["version"])
    except (OSError, ValueError, KeyError):
        return []
    old = previous.get("metadata") or {}
    if previous.get("content_hash") != subject.get("content_hash") or not old.get("source_revision"):
        return []
    if old["source_revision"] == render["source_revision"]:
        return []
    old_manifest = old.get("source_manifest") or {}
    if old_manifest.get("dependency_mode") != render["source_manifest"].get("dependency_mode"):
        # A source-only observation and a compiler manifest can name different inventories for identical text.
        def tex_hashes(manifest):
            return {r["path"]: r["sha256"] for r in manifest.get("files", []) if r.get("path", "").endswith(".tex")}
        before, after = tex_hashes(old_manifest), tex_hashes(render["source_manifest"])
        if not any(before[p] != after[p] for p in before.keys() & after.keys()):
            return []
    return reviewer_navigation(rows)


_PASSAGE = {"type": "object", "properties": {"path": {"type": "string"}, "quote": {"type": "string"},
                                            "line": {"type": "integer", "minimum": 1}}, "required": ["path", "quote"]}
RESPONSE_SCHEMA = {"type": "array", "description": "Optional argument on an explicitly assigned versioned Analysis report, independent of previous peer comments. You may disagree in whole or part, leave a question open, or retain the manuscript. Use a few exact UTF-8 passages in the actual TeX and source evidence, including a derivation or counterexample if relevant. A located argument is not scientific verification.",
    "items": {"type": "object", "properties": {"artifact_id": {"type": "string"}, "version": {"type": "integer"},
        "content_hash": {"type": "string"}, "action": {"type": "string", "enum": ["revised", "no_change", "partly_addressed", "unresolved"]},
        "reasoning": {"type": "string"}, "passages": {"type": "array", "items": _PASSAGE},
        "evidence": {"type": "array", "items": _PASSAGE}}, "required": ["artifact_id", "version", "action", "reasoning"]}}
