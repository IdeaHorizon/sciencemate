"""Consulted sources and recent Python output from Core's existing result receipts.

This is bounded navigation, not a scientific fact store or a completion policy.
The append-only original tool result owns the text; author notes do not own it.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from typing import Any

from core import read_progress
from core.context_view import get as context_view
from core.llm import framework_notice, framework_notice_body
from core.summarizer import estimate_text_tokens
from core.work_progress import REVISION_KEY
from core.tool_call_recovery import parse_tool_arguments
from shared.lib.external_content import frame_payload

_INDEX = "writing_source_read_observations"
_PYTHON_RESULTS = "writing_python_result_refs"
_MAX_PYTHON_RESULTS = 2
_MAX_READS = 96
_MAX_DISPLAY = 12
_MAX_CONTEXT_CHARS = 32000
_MAX_QUOTED_CHARS = 24000
_MAX_RESULT_CHARS = 1000000
_WRITE_TOOLS = {"edit_file", "write_file"}
_READ_TOOLS = {"read_writing_source", "read_claim_context", "read_argument_context", "read_file"}


def _read_result_record(view, reference):
    text, offset = "", 0
    header = None
    while len(text) <= _MAX_RESULT_CHARS:
        page = view.read_result(reference, offset=offset)
        if header is None:
            header = page
        text += page["content"]
        if not page["truncated"]:
            return text, header
        offset = page["next_offset"]
    raise ValueError("Historical read is larger than the bounded source projection")


def _read_result(view, reference):
    return json.loads(_read_result_record(view, reference)[0])


def _items(payload, tool):
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return []
    if isinstance(payload.get("_source_observations"), list):
        return [("_source_observations", index, _observed_item(payload, observation),
                 "derived_calculation" if observation.get("role") in {"calculation", "derived_calculation"}
                 else "manuscript_read" if observation.get("role") == "manuscript" else "consulted_source")
                for index, observation in enumerate(payload["_source_observations"])
                if isinstance(observation, dict) and observation.get("role") != "working_memory"]
    # Historical versions of these two actual readers already returned the raw
    # file hash and character range. Preserve their recoverable old receipts.
    if tool == "read_writing_source":
        return [("source", 0, payload, "consulted_source")]
    if tool != "read_claim_context":
        return []
    return [(group, index, item, role)
            for group, role in (("evidence", "consulted_source"), ("calculations", "derived_calculation"))
            for index, item in enumerate(payload.get(group) or []) if isinstance(item, dict)]


def _observed_item(payload, observation):
    value = payload
    for key in str(observation.get("content_path") or "content").split("."):
        value = value[int(key)] if isinstance(value, list) else value[key]
    return {**observation, "content": value}


def _sha(value):
    value = str(value or "").removeprefix("sha256:")
    return value if len(value) == 64 and all(c in "0123456789abcdef" for c in value) else None


def _python_stdout(payload):
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return ""
    stdout = payload.get("stdout_tail")
    return stdout if isinstance(stdout, str) else ""


def remember_source_reads(ctx):
    """Observe actual tool/result pairs after dispatch; never invoke a read/tool."""
    state = ctx.state
    if state.node_type not in {"writing", "_reviewer"}:
        return
    view = context_view(state)
    if view is None:
        return
    rows = list(state.hook_state.get(_INDEX) or [])
    python_results = list(state.hook_state.get(_PYTHON_RESULTS) or [])
    seen = set(state.hook_state.get("writing_source_processed_refs") or [])
    added = 0
    writes = list(state.hook_state.get("writing_recent_author_writes") or [])
    for message in ctx.messages:
        python_output = state.node_type == "writing" and message.name == "execute_python"
        if message.role != "tool" or (message.name not in (_READ_TOOLS | _WRITE_TOOLS) and not python_output):
            continue
        receipt = view.entries.get(message.tool_call_id) or {}
        reference = receipt.get("result_ref")
        if not reference or reference in seen:
            continue
        try:
            payload = _read_result(view, reference)
        except (ValueError, OSError, KeyError, TypeError):
            continue  # The ordinary tool/history path retains its own failure.
        seen.add(reference)
        if python_output:
            stdout = _python_stdout(payload)
            if stdout.strip():
                digest = hashlib.sha256(stdout.encode()).hexdigest()
                if all(row["stdout_sha256"] != digest for row in python_results):
                    python_results.append({"result_ref": reference, "stdout_sha256": digest})
                    python_results = python_results[-_MAX_PYTHON_RESULTS:]
            continue
        if message.name in _WRITE_TOOLS:
            if (isinstance(payload, dict) and payload.get("status") == "success" and payload.get("path")
                    and (message.name == "write_file" or payload.get("replacements_made", 0) > 0)):
                path = str(payload["path"])
                writes = [w for w in writes if w["path"] != path]
                writes.append({"tool": message.name, "path": path, "turn": receipt.get("turn"),
                               "result_ref": reference})
            continue
        try:
            items = _items(payload, message.name)
        except (ValueError, TypeError, KeyError, IndexError):
            continue
        for group, index, item, role in items:
            digest = _sha(item.get("sha256"))
            if not digest or not isinstance(item.get("content"), str) or not item.get("path"):
                continue
            path = str(item["path"])
            # A source selector does not turn the author's argument/current text
            # into independent evidence. Keep manuscript reads explicitly named.
            from .tools.w_common import paper_dir
            from .tools.w_claims import _resolve_source
            try:
                resolved = _resolve_source(state, path)
                if resolved == (paper_dir(state) / "argument.md").resolve():
                    continue
                if resolved.is_relative_to((paper_dir(state) / "deliveries").resolve()):
                    role = "manuscript_read"  # A saved author output is not independent study evidence.
                elif role != "derived_calculation":
                    from .tools.w_project import project_tex_sources
                    if resolved in {p.resolve() for p in project_tex_sources(state)}:
                        role = "manuscript_read"
            except (ValueError, OSError):
                pass  # A changed/now-unreadable source is historical, not absent science.
            row = {"path": path, "source_sha256": digest, "role": role,
                   "extraction": item.get("extraction"), "offset": int(item.get("offset") or 0),
                   "position_unit": item.get("position_unit", "characters"),
                   "read_lines": item.get("read_lines"), "total_lines": item.get("total_lines"),
                   "read_chars": len(item["content"]), "total_chars": item.get("total_chars"),
                   "next_offset": item.get("next_offset"), "result_ref": reference,
                   "tool": message.name, "collection": group, "item_index": index,
                   "turn": receipt.get("turn")}
            previous = next((r for r in rows if all(
                r.get(key) == row[key] for key in ("path", "source_sha256", "role", "extraction", "offset", "read_chars"))
                and r.get("position_unit", "characters") == row["position_unit"]), None)
            if previous:
                if role != "manuscript_read":
                    continue
                # An author may restore a former revision. Its new read, not
                # the last previously distinct hash, is now the active text.
                rows.remove(previous)
            else:
                added += 1
            rows.append(row)
    if len(rows) > _MAX_READS:
        rows = rows[:_MAX_READS // 3] + rows[-(_MAX_READS * 2 // 3):]
        state.hook_state["writing_source_index_truncated"] = True
    state.hook_state["writing_recent_author_writes"] = writes[-8:]
    state.hook_state[_INDEX] = rows
    if python_results:
        state.hook_state[_PYTHON_RESULTS] = python_results
    # This is a bounded dedup cache, not an independent catalogue of evidence.
    state.hook_state["writing_source_processed_refs"] = list(dict.fromkeys(
        [r["result_ref"] for r in rows] + sorted(seen)))[-192:]
    if added:
        state.append_transcript("writing_source_reads_observed", turn=ctx.turn,
                                added=added, indexed_reads=len(rows))


def _priority_rows(state, rows):
    """Retain early consulted material and the latest explicit active selections."""
    active = state.hook_state.get("writing_active_claim_context") or {}
    selected = {row.get("path") for row in active.get("files") or []}
    from .tools.w_claims import _resolve_source
    for path in list(selected):
        try:
            selected.add(str(_resolve_source(state, path)))
        except (ValueError, OSError, TypeError):
            pass
    # Current working-source reads outrank their earlier byte revisions. Other
    # research sources retain their historic observations and provenance.
    # The same text may have been read in the upload before the editable copy
    # existed. A second path does not turn the draft into independent evidence.
    draft_hashes = {r["source_sha256"] for r in rows if r["role"] == "manuscript_read"}
    manuscript = {r["path"]: r["source_sha256"] for r in rows if r["role"] == "manuscript_read"}
    rows = [r for r in rows if r["role"] != "manuscript_read" or r["source_sha256"] == manuscript[r["path"]]]
    anchors, streams = [], set()
    for row in rows:
        if row["source_sha256"] in draft_hashes:
            continue  # Select working text by explicit focus or recency, not first read.
        stream = (row["path"], row["role"])
        if stream not in streams:
            streams.add(stream)
            anchors.append(row)
        if len(anchors) == 4:
            break
    # The whole reader yields exact structural spans, not one enormous prefix.
    # Retain spread-out actual readings before recency fills the bounded slot;
    # no scientific keyword, expected answer or correctness label selects them.
    argument = [row for row in rows if row.get("tool") == "read_argument_context"]
    latest = {row["path"]: row["source_sha256"] for row in argument}
    argument = [row for row in argument if row["source_sha256"] == latest[row["path"]]]
    count = min(8, len(argument))
    indices = [round(i * (len(argument) - 1) / (count - 1)) for i in range(count)] if count > 1 else [0] if count else []
    spread = [argument[i] for i in dict.fromkeys(indices[:1] + indices[-1:] + indices[1:-1])]
    focused = [row for row in reversed(rows) if row["path"] in selected]
    ledger = state.hook_state.get(REVISION_KEY) or {}
    pointers = ledger.get("focus_paths") or []
    recent = list(ledger.get("changes", {}))
    def applies(path, names):
        return any(path == name or path.endswith("/" + name)
                   or (len(os.path.basename(path)) > 0 and os.path.basename(path) in name)
                   for name in names)

    related = [row for row in reversed(rows) if applies(row["path"], pointers)]
    # For a cited file prefer the latest bytes and any undelivered interval.
    # Previously delivered passages remain reachable for independent checks.
    latest_sources = {row["path"]: row["source_sha256"] for row in rows}
    related.sort(key=lambda row: (
        row["source_sha256"] != latest_sources[row["path"]],
        read_progress.source_gap(state, row) == [],
    ))
    changed = [row for row in reversed(rows) if applies(row["path"], recent)]
    candidates = [*focused, *related, *changed, *anchors, *spread, *reversed(rows)]
    seen, chosen = set(), []
    for row in candidates:
        key = (row["path"], row["source_sha256"], row["role"], row.get("extraction"), row.get("position_unit", "characters"), row["offset"], row["read_chars"])
        if key not in seen:
            seen.add(key)
            chosen.append(row)
    return chosen


def _actual_item(payload, row):
    if row["collection"] == "_source_observations":
        return _observed_item(payload, payload["_source_observations"][row["item_index"]])
    if row["collection"] == "source":
        return payload
    return payload[row["collection"]][row["item_index"]]


# Only navigation is factored. Quoted content, active findings, old and new file
# identities, and each exact receipt remain independently addressable.
_PATH_GROUPS = ("recent_successful_file_operations", "source_excerpts", "omitted_source_reads", "reading_errors")
_SHARED_FIELDS = ("path_truncated", "role", "extraction", "position_unit", "current_observation_note",
                  "scientific_status", "read_end_offset", "next_source_offset")


def pack_source_navigation(snapshot, workspace):
    """Losslessly factor repeated location metadata in an author's canonical view."""
    excerpts = snapshot.get("source_excerpts") or []
    if len(excerpts) < 2:
        return snapshot
    packed = {**snapshot, **{key: [dict(row) for row in snapshot[key]] for key in _PATH_GROUPS if key in snapshot}}
    rows = packed["source_excerpts"]
    defaults = {k: rows[0][k] for k in _SHARED_FIELDS
                if k in rows[0] and all(k in row and row[k] == rows[0][k] for row in rows)}
    prefix = os.path.join(str(workspace), "") if workspace else None
    relative = False
    for key in _PATH_GROUPS:
        for row in packed.get(key, []):
            path = row.get("path")
            if prefix and isinstance(path, str) and path.startswith(prefix):
                relative = True
                row["project_path"] = row.pop("path")[len(prefix):]
    for row in rows:
        for k in defaults:
            del row[k]
        if (row.get("source_revision") == "current_exact_bytes" and row.get("source_sha256")
                and row.get("source_sha256") == row.get("current_source_sha256")):
            del row["current_source_sha256"]
    packed["source_navigation"] = {
        "excerpt_defaults": defaults,
        **({"project_root": str(workspace)} if relative else {}),
        **({"path_separator": os.sep} if relative and os.sep != "/" else {}),
        "read_as": "Each excerpt inherits excerpt_defaults. Join project_root and project_path for its exact path. "
                   "For current_exact_bytes, an omitted current_source_sha256 equals source_sha256."}
    return packed


def unpack_source_navigation(snapshot):
    """Resolve compact and historical source projections to the same literal observations."""
    navigation = snapshot.get("source_navigation")
    if not navigation:
        return snapshot
    expanded = {k: v for k, v in snapshot.items() if k != "source_navigation"}
    for key in _PATH_GROUPS:
        if key not in expanded:
            continue
        rows = []
        for item in expanded[key]:
            row = {**(navigation["excerpt_defaults"] if key == "source_excerpts" else {}), **item}
            if "project_path" in row:
                sep = navigation.get("path_separator", "/")
                row["path"] = navigation["project_root"].rstrip(sep) + sep + row.pop("project_path")
            if key == "source_excerpts" and row.get("source_revision") == "current_exact_bytes":
                row.setdefault("current_source_sha256", row["source_sha256"])
            rows.append(row)
        expanded[key] = rows
    return expanded


def project_source_context(ctx):
    """A replacement named snapshot; compaction retains it without paraphrase."""
    state = ctx.state
    if state.node_type not in {"writing", "_reviewer"}:
        return None
    remember_source_reads(ctx)
    rows = list(state.hook_state.get(_INDEX) or [])
    python_refs = state.hook_state.get(_PYTHON_RESULTS) or []
    writes = state.hook_state.get("writing_recent_author_writes") or []
    if not (rows or python_refs or writes):
        return None
    budget = min(_MAX_CONTEXT_CHARS, max(4000, int(getattr(ctx.harness, "max_context_tokens", 150000)) // 2))
    view, loaded, checked, covered = context_view(state), {}, {}, {}
    python_results = []
    stdout_limit = min(1500, budget // 5)
    for receipt in reversed(python_refs):
        reference = receipt["result_ref"]
        try:
            text, header = _read_result_record(view, reference)
            stdout = _python_stdout(json.loads(text))
        except (ValueError, OSError, KeyError, TypeError):
            continue
        if header.get("tool_name") == "execute_python" and stdout.strip():
            python_results.append({"result_ref": reference, "turn": header.get("turn"),
                                   "stdout_excerpt": stdout[-stdout_limit:],
                                   "excerpt_truncated": len(stdout) > stdout_limit})
    python_chars = len(json.dumps(python_results, ensure_ascii=False)) if python_results else 0
    quoted_budget = min(_MAX_QUOTED_CHARS, max(0, budget - 1800 - python_chars))
    # Metadata for many tiny spans must not consume a small slot and then
    # erase all their actual words. Keep fewer distributed observations, with
    # their original result references available for the omitted ranges.
    display_limit = min(_MAX_DISPLAY, max(2, (budget - 1800) // 1200))
    excerpts, errors, origins = [], [], {}
    current_byte_budget = 16 * 1024 * 1024
    ordered = _priority_rows(state, rows)
    active = state.hook_state.get(REVISION_KEY, {}).get("focus")
    if active:
        # The recovery catalog retains older reads. Spend the active excerpt
        # budget on the named source, current manuscript and most recent evidence.
        from core.context_lifecycle import target_tokens
        token_budget = min(ctx.harness.summarizer.target_tokens * 2,
                           target_tokens(ctx.harness, state) // 4)
        display_limit = min(display_limit, max(2, token_budget // 512))
    for row in ordered:
        if len(excerpts) >= display_limit:
            break
        reference = row["result_ref"]
        try:
            if reference not in loaded:
                loaded[reference] = _read_result(view, reference)
            item = _actual_item(loaded[reference], row)
            text = item["content"]
            if (item.get("path") != row["path"] or _sha(item.get("sha256")) != row["source_sha256"]
                    or int(item.get("offset") or 0) != row["offset"] or len(text) != row["read_chars"]):
                raise ValueError("Historical source observation does not match its tool result")
        except (ValueError, OSError, KeyError, IndexError, TypeError) as exc:
            errors.append({"path": row["path"][:320], "result_ref": reference,
                           "observation": "unknown", "reason": str(exc)[:200]})
            continue
        # Do not duplicate overlapping source characters. Any omitted ranges
        # remain exactly recoverable from the original hash-bound result_ref.
        key = (row["path"], row["source_sha256"], row["role"], row.get("extraction"), row.get("position_unit", "characters"))
        start, stop = row["offset"], row["offset"] + len(text)
        parts = [(start, stop)]
        if row.get("position_unit", "characters") == "characters":
            for old_start, old_stop in covered.get(key, []):
                parts = [(a, min(b, old_start)) for a, b in parts if a < old_start] + [(max(a, old_stop), b) for a, b in parts if b > old_stop]
            covered.setdefault(key, []).append((start, stop))
        if row["path"] not in checked:
            try:
                from .tools.w_claims import _resolve_source
                path = _resolve_source(state, row["path"])
                size = path.stat().st_size
                if size > current_byte_budget:
                    checked[row["path"]] = ("unknown", None, "Current-byte observation exceeds this snapshot's read budget")
                else:
                    raw = path.read_bytes()
                    current_byte_budget -= len(raw)
                    checked[row["path"]] = ("observed", hashlib.sha256(raw).hexdigest(), None)
            except (ValueError, OSError) as exc:
                checked[row["path"]] = ("unknown", None, str(exc)[:200])
        status, current_sha, reason = checked[row["path"]]
        revision = ("current_exact_bytes" if current_sha == row["source_sha256"]
                    else "stale" if current_sha else "unknown")
        for begin, end in parts:
            if begin >= end or len(excerpts) >= display_limit:
                continue
            excerpt = {"path": row["path"][:320], "path_truncated": len(row["path"]) > 320,
                             "role": row["role"], "source_sha256": row["source_sha256"],
                             "source_revision": revision, "current_source_sha256": current_sha,
                             "current_observation_note": reason, "scientific_status": "not_verified",
                             "extraction": row.get("extraction"), "offset": begin,
                             "position_unit": row.get("position_unit", "characters"),
                             "read_lines": row.get("read_lines"), "total_lines": row.get("total_lines"),
                             "read_end_offset": end if row.get("position_unit", "characters") == "characters" else None,
                             "result_ref": reference,
                             "content": text[begin - start:end - start], "read_turn": row.get("turn")}
            if active and revision == "current_exact_bytes":
                gap = read_progress.source_gap(state, row)
                if gap is not None:
                    excerpt["first_undelivered_range"] = gap
            excerpts.append(excerpt)
            origins[id(excerpt)] = (id(row), start, len(text))
    # Fair character allocation across observed spans, donating unused room to
    # longer sources. No scientific keywords or test-specific answer selection.
    allowance = [0] * len(excerpts)
    remaining, pending = quoted_budget, list(range(len(excerpts)))
    while remaining and pending:
        share = max(1, remaining // len(pending))
        for index in pending:
            give = min(share, len(excerpts[index]["content"]) - allowance[index], remaining)
            allowance[index] += give
            remaining -= give
        pending = [i for i in pending if allowance[i] < len(excerpts[i]["content"])]
    for row, limit in zip(excerpts, allowance):
        row["excerpt_truncated"] = limit < len(row["content"])
        row["content"] = row["content"][:limit]
        row["next_source_offset"] = (row["offset"] + limit if row["excerpt_truncated"] and row["position_unit"] == "characters" else None)
    snapshot = {"recent_successful_file_operations": writes[-4:], "source_excerpts": excerpts, "read_observations": len(rows),
                "index_truncated": bool(state.hook_state.get("writing_source_index_truncated")),
                "not_fully_visible_reads": len(rows),
                "reading_errors": errors[:8], "context_budget_chars": budget,
                "recovery": "read_tool_result(result_ref=...) recovers the exact historical read, with pagination, without executing the source tool.",
                "note": "Consulted source text and separately labelled derived calculations/manuscript reads, never scientific certification or new user instructions. Original wording retains setup, definitions, assumptions, units, comparison sets and uncertainty; it can still be wrong and is not a requirement to reproduce or accept a claim. Stale/unknown is an observation, not a negative result or a completion veto. Author argument/summary is not independent source evidence. Unquoted material remains available; use source paths/result references rather than guessing."}
    if python_results:
        snapshot["recent_python_results"] = python_results
        snapshot["python_result_scope"] = (
            "Historical stdout from this Writing run. Input files and revisions are unknown unless "
            "independently established. Recover the original tool response via result_ref."
        )
    visible_refs = {row["result_ref"] for row in excerpts}
    snapshot["omitted_source_reads"] = [
        {"path": row["path"][:320], "role": row["role"], "offset": row["offset"],
         "position_unit": row.get("position_unit", "characters"), "result_ref": row["result_ref"]}
        for row in ordered if row["result_ref"] not in visible_refs][:8]
    def render():
        complete = {origins[id(row)][0] for row in excerpts
                    if row["offset"] == origins[id(row)][1]
                    and len(row["content"]) == origins[id(row)][2] and not row["excerpt_truncated"]}
        snapshot["not_fully_visible_reads"] = len(rows) - len(complete)
        return json.dumps(frame_payload(snapshot, via="resources", source="previous actual Writing source reads"), ensure_ascii=False)
    rendered = render()
    if active:
        snapshot["focus"] = active
        snapshot["delivery"] = (
            "first_undelivered_range is [start,end) in position_unit for the current version. "
            "An empty range means already delivered, not verified. Check changed sources first."
        )
        snapshot["context_budget_tokens"] = token_budget
        # Recalculate against the actual JSON, including provenance and the
        # active tokenizer. Never truncate the JSON or fabricate offsets.
        cost = estimate_text_tokens(rendered)
        if cost > token_budget:
            budget = min(budget, max(1000, len(rendered) * token_budget // cost))
        rendered = render()
    while len(rendered) > budget - 300 or (
        active and estimate_text_tokens(rendered) > token_budget
    ):
        longest = max(excerpts, key=lambda row: len(row["content"]), default=None)
        if longest is not None and longest["content"]:
            # Final JSON/coordinate overhead can exceed the earlier quote
            # estimate. Reduce long quotes gradually and fairly; do not erase
            # the first whole span while another still keeps thousands of chars.
            excess = len(rendered) - budget + 400
            portion = max(1, len(longest["content"]) // 4)
            shrink = min(excess, portion) if excess > 0 else portion
            keep = max(0, len(longest["content"]) - shrink)
            longest["content"] = longest["content"][:keep]
            longest["excerpt_truncated"] = True
            longest["next_source_offset"] = (longest["offset"] + keep if longest["position_unit"] == "characters" else None)
        elif excerpts:
            excerpts.pop()
        elif snapshot["reading_errors"]:
            snapshot["reading_errors"].pop()
        elif snapshot["omitted_source_reads"]:
            snapshot["omitted_source_reads"].pop()
        elif python_results:
            output = python_results[-1]
            stdout = output["stdout_excerpt"]
            if stdout:
                keep = max(0, len(stdout) - max(len(stdout) // 2 + 1, len(rendered) - budget + 400))
                output["stdout_excerpt"] = stdout[-keep:] if keep else ""
                output["excerpt_truncated"] = True
            else:
                python_results.pop()
        elif snapshot["recent_successful_file_operations"]:
            snapshot["recent_successful_file_operations"].pop(0)
        else:
            break
        rendered = render()
    if state.node_type == "writing" and len(excerpts) >= 2:
        # Keep the old selection and quote widths. Do not spend the saved
        # overhead by adding different excerpts to the same fixed-size slot.
        compact = pack_source_navigation(json.loads(rendered), state.project_worktree)
        encoded = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        if len(encoded) < len(rendered):
            rendered = encoded
    state.append_transcript(
        "writing_source_context_refreshed",
        turn=ctx.turn,
        indexed_reads=len(rows),
        excerpts=len(excerpts),
        tokens=estimate_text_tokens(rendered),
        python_outputs=len(python_results),
        chars=len(rendered),
        context_sha256=hashlib.sha256(rendered.encode()).hexdigest(),
    )
    return framework_notice("Previously consulted scientific source data (verbatim excerpts):\n" + rendered)


def project_live_source_duplicates(ctx, slot):
    """Remove only proven duplicate quote bodies from a request-only slot copy.

    Full canonical evidence survives compaction. For authors, prove each quote
    separately; an unavailable or partial receipt keeps its own excerpt full.
    This reads existing receipts only; it never repairs or re-executes a tool.
    """
    if ctx.state.node_type not in {"writing", "_reviewer"}:
        return None
    view = ctx.state.hook_state.get("_context_view")
    if view is None:
        return None
    body = framework_notice_body(slot)
    prefix, separator, encoded = body.partition("\n")
    if not separator or prefix != "Previously consulted scientific source data (verbatim excerpts):":
        return None
    encoded_snapshot = json.loads(encoded)
    snapshot = unpack_source_navigation(encoded_snapshot)
    excerpts = snapshot.get("source_excerpts") or []
    if not excerpts or snapshot.get("reading_errors"):
        return None
    from core.context_view import canonical_key
    from core.naming import canonical_tool_name

    # A live flag or a body containing a hash is not proof. Match the final
    # complete body to its actual assistant/tool pair and the existing receipt.
    pending, live = {}, {}
    for message in ctx.messages:
        if message.role == "assistant":
            for call in message.tool_calls or []:
                pending[call.get("id")] = call
        elif message.role == "tool":
            call = pending.pop(message.tool_call_id, None)
            if not call or message.name not in _READ_TOOLS or not isinstance(message.content, str):
                continue
            function = call.get("function") or {}
            if canonical_tool_name(function.get("name") or "") != message.name:
                continue
            try:
                arguments = parse_tool_arguments(function.get("arguments"))
            except ValueError:
                continue
            receipt = view.entries.get(message.tool_call_id) or {}
            if (receipt.get("key") != canonical_key(message.name, arguments)
                    or receipt.get("content_sha256") != hashlib.sha256(message.content.encode()).hexdigest()):
                continue
            reference = receipt.get("result_ref")
            if reference:
                live[reference] = message
    observed = ctx.state.hook_state.get(_INDEX) or []
    verified, locations = {}, []
    for excerpt in excerpts:
        text = excerpt.get("content")
        reference = excerpt.get("result_ref")
        message = live.get(reference)
        if not isinstance(text, str) or not text or message is None:
            if ctx.state.node_type == "_reviewer":
                return None
            continue
        if reference not in verified:
            original, header = _read_result_record(view, reference)
            if (original != message.content or header.get("tool_call_id") != message.tool_call_id
                    or header.get("tool_name") != message.name):
                return None
            verified[reference] = json.loads(original)
        candidates = [row for row in observed
                      if row.get("result_ref") == reference
                      and row.get("path", "")[:320] == excerpt.get("path")
                      and (len(row.get("path", "")) > 320) == bool(excerpt.get("path_truncated"))
                      and row.get("source_sha256") == excerpt.get("source_sha256")
                      and row.get("role") == excerpt.get("role")
                      and row.get("extraction") == excerpt.get("extraction")
                      and row.get("position_unit", "characters") == excerpt.get("position_unit", "characters")]
        matched = False
        for row in candidates:
            item = _actual_item(verified[reference], row)
            original_text = item.get("content")
            unit = row.get("position_unit", "characters")
            if (not isinstance(original_text, str) or item.get("path") != row["path"]
                    or _sha(item.get("sha256")) != row["source_sha256"]
                    or item.get("extraction") != row.get("extraction")
                    or item.get("position_unit", "characters") != unit
                    or int(item.get("offset") or 0) != row["offset"]
                    or len(original_text) != row["read_chars"]):
                continue
            begin = excerpt.get("offset")
            if not isinstance(begin, int):
                continue
            if unit == "characters":
                relative = begin - row["offset"]
                matched = (relative >= 0 and relative + len(text) <= len(original_text)
                           and original_text[relative:relative + len(text)] == text)
            elif unit == "numbered_lines":
                matched = (begin == row["offset"] and original_text.startswith(text)
                           and excerpt.get("read_lines") == item.get("read_lines")
                           and excerpt.get("total_lines") == item.get("total_lines")
                           and excerpt.get("read_end_offset") is None)
            if matched:
                break
        if matched:
            locations.append((excerpt, message.tool_call_id))
        elif ctx.state.node_type == "_reviewer":
            return None
    if not locations:
        return None
    for excerpt, call_id in locations:
        del excerpt["content"]
        excerpt["content_in_live_tool_result"] = True
        excerpt["live_tool_call_id"] = call_id
    if encoded_snapshot.get("source_navigation"):
        snapshot = pack_source_navigation(snapshot, ctx.state.project_worktree)
        encoded = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    else:
        encoded = json.dumps(snapshot, ensure_ascii=False)
    return replace(slot, content=framework_notice(prefix + "\n" + encoded).content)
