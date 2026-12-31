"""Revision navigation from observed evidence and the current editable manuscript.

The counters trigger recovery, never a scientific verdict or permission to
publish. The checkpoint contains hashes and item indices, not another draft.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from core import read_progress, supervision, work_progress
from core.llm import framework_notice
from core.secrets import is_sensitive_path, redact
from core.side_effect_contract import promised_read_only
from core.tool_call_cache import cached_receipt
from shared.lib.external_content import frame_payload

from . import revision_evidence as evidence
from .tools.w_claims import _mask_comments
from .tools.w_common import paper_dir, worktree_root
from .tools.w_project import project_spec, project_tex_sources

_KEY = work_progress.REVISION_KEY
# Two separate windows allow a changed strategy after the first intervention.
_WINDOW = 9
_REPEAT_THRESHOLD = 6
_REVIEW_AFTER = 12
_MAX_FILE = 4 * 1024 * 1024


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _assignment(state):
    inputs = state.hook_state.get("node_inputs") or {}
    delta = inputs.get("writing_revision_delta")
    current = delta if isinstance(delta, dict) else inputs
    plan = current.get("writing_work") or inputs.get("writing_work") or {}
    scope = plan.get("scope")
    if scope == "read_only" or promised_read_only(state) is not None:
        return None
    segment = state.hook_state.get("_node_work_segment") or {}
    stage = str(segment.get("stage", "")).split(":")[0]
    items = [r for r in current.get("revision_items") or [] if isinstance(r, dict)]
    action = current.get("revision_action") or {}
    if not items and isinstance(action, dict):
        items = [
            {"location": k, "concern_ids": [k], "check": "核对原意见与对应证据，修订或说明反驳依据"}
            for k in action.get("concern_ids") or []
            if isinstance(k, str)
        ]
    target = current.get("edit_target") or plan.get("edit_target")
    if not (items or target or action or delta or current.get("rewrite_spec")
            or current.get("mode") == "revise" or scope == "focused_edit"
            or stage in {"author_revision", "final_repair", "layout_revision"}):
        return None
    # Only a new assignment or stage changes the identity of its evidence.
    # Separate user directions reset observation windows, not file history.
    identity = [state.run_id, segment, current]
    return identity, items, target


def _target(state, spec, name):
    """Never probe a caller-supplied path outside the selected working copy."""
    base = Path(spec["root"]).resolve()
    if not isinstance(name, str) or not name or not base.is_relative_to(paper_dir(state).resolve()):
        return None
    try:
        path = (base / name).resolve()
        if (path.is_relative_to(base) and not is_sensitive_path(path)
                and path.suffix.lower() in {".tex", ".bib", ".md", ".txt", ".rst", ".qmd"}):
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _read_source(path):
    """Read the text and its exact byte revision together, including a possible BOM."""
    import os
    from shared.lib.filesystem import open_regular_input

    if not path or not path.is_file() or path.stat().st_size > _MAX_FILE:
        return None
    with os.fdopen(open_regular_input(path), "rb") as handle:
        raw = handle.read(_MAX_FILE + 1)
    if len(raw) > _MAX_FILE:
        return None
    return raw, raw.decode("utf-8-sig")


def _literal_anchor(text, fragment):
    """A unique literal plus its position in the surrounding passage."""
    if not isinstance(fragment, str) or not fragment.strip() or text.count(fragment) != 1:
        return None
    left, _, right = text.partition(fragment)
    return _digest(left[-20:] + "\0" + right[:20])


def _entry(state, spec, target):
    main = spec["main_tex"]
    if isinstance(target, str) and target:
        candidate = ((worktree_root(state) or paper_dir(state)) / target).resolve()
        if candidate != Path(spec["root"]) / main and _target(state, spec, str(candidate)):
            main = str(candidate)
    return main


def _observe(state, ledger, items, target, *, recheck=False):
    spec = project_spec(state)
    if not Path(spec["root"]).resolve().is_relative_to(paper_dir(state).resolve()):
        return {}, []
    main = _entry(state, spec, target)
    requested = {i: item.get("path") or main for i, item in enumerate(items, 1)
                 if not recheck or _literal(item)}
    paths = {i: _target(state, spec, name) for i, name in requested.items()}
    if not paths and not recheck:
        paths[0] = _target(state, spec, main)
    if not recheck and not any(item.get("path") for item in items) and main == spec["main_tex"]:
        # A native revision can change an included section rather than main.tex.
        # Discover once. Do not scan or load research materials on every read.
        if "sources" not in ledger:
            ledger["sources"] = [str(p) for p in project_tex_sources(state)]
        for n, source in enumerate(ledger["sources"], 1):
            paths[-n] = _target(state, spec, source)
    by_path, current, matched = {}, {}, []
    for index, path in paths.items():
        if path:
            by_path.setdefault(path, []).append(index)
    for path, indices in by_path.items():
        try:
            source = _read_source(path)
        except (OSError, ValueError):
            continue
        if not source:
            continue
        text = _mask_comments(source[1]) if path.suffix.lower() == ".tex" else source[1]
        if not text.strip():
            continue
        if not recheck:
            current[str(path)] = _digest(str(path) + "\0" + " ".join(text.split()))
        for index in indices:
            if index <= 0 or not _literal(items[index - 1]):
                continue
            item = items[index - 1]
            key, anchors = str(index), ledger["anchors"]
            if key not in anchors:
                anchors[key] = _literal_anchor(text, item["before"])
            if anchors[key] and _literal_anchor(text, item["after"]) == anchors[key]:
                matched.append(index)
    return current, sorted(matched)


def _literal(item):
    return (all(isinstance(item.get(k), str) and item[k].strip() for k in ("before", "after"))
            and item["before"].split() != item["after"].split())


def _edit_passage(state, item, index, target, *, matched):
    """Look up one explicit repair on the live copy, never in a previous draft."""
    fragment = item.get("after" if matched else "before")
    if not isinstance(fragment, str) or not fragment.strip():
        return None
    from .tools.w_claims import _resolve_source

    spec = project_spec(state)
    name = item.get("path") or _entry(state, spec, target)
    path = _target(state, spec, name)
    gap = {"item": index, "status": "reread_target"}
    try:
        if not path or _resolve_source(state, str(path)) != path:
            return gap
        # The edit target is scoped even if the excerpt is ambiguous. Full
        # replacements still need an independent version witness in that case.
        state.hook_state["_edit_file_focus"] = {"path": str(path)}
        source = _read_source(path)
    except (ValueError, OSError, RuntimeError):
        return gap
    if not source:
        return gap
    raw, text = source
    # edit_file matches the raw text. Mask only the intersecting lines to
    # exclude a literal in a TeX comment without parsing the whole source again.
    if len(fragment) > 1800 or text.count(fragment) != 1:
        return gap
    at = text.index(fragment)
    if path.suffix.lower() == ".tex":
        line = text.rfind("\n", 0, at) + 1
        if not _mask_comments(text[line:at + len(fragment)]).endswith(fragment):
            return gap
    start = max(0, at - 160)
    stop = min(len(text), at + len(fragment) + 160)
    excerpt = text[start:stop]
    if redact(excerpt) != excerpt:
        return gap
    digest = hashlib.sha256(raw).hexdigest()
    path = str(path)
    state.hook_state["_edit_file_focus"] = {"path": path, "sha256": digest}
    return {"item": index, "path": path, "sha256": digest,
            "first_line": text.count("\n", 0, start) + 1, "source_excerpt": excerpt,
            "match_start_in_excerpt": at - start, "match_chars": len(fragment),
            "status": "replacement_present" if matched else "current_literal"}


def begin(ctx):
    state = ctx.state
    state.hook_state.pop("_edit_file_focus", None)
    assignment = _assignment(state) if state.node_type == "writing" else None
    if not assignment:
        state.hook_state.pop(_KEY, None)
        state.hook_state.pop("_refocus_after_stall", None)
        return
    scope, items, target = assignment
    identity = _digest(json.dumps(scope, sort_keys=True, default=str))
    direction = [state.hook_state.get("_supervision_user_version"),
                 state.hook_state.get("_user_utterances")]
    ledger = state.hook_state.get(_KEY, {})
    if ledger and "direction" not in ledger:
        # Before separate direction tracking, the checkpoint used a combined digest.
        legacy = _digest(json.dumps([*scope, *direction], sort_keys=True, default=str))
        if ledger.get("identity") == legacy:
            ledger["identity"] = identity
    if ledger.get("identity") != identity:
        state.hook_state.pop("_refocus_after_stall", None)
        ledger = {"identity": identity, "anchors": {}, "window": [], "rounds": 0,
                  "intervened": False, "matched": [], "seen": [], "best_matches": 0}
        current, _ = _observe(state, ledger, items, target)
        ledger["seen"] = list(current.values())
        ledger["versions"] = current
        state.hook_state[_KEY] = ledger
    elif ledger["matched"]:
        # Revalidate after external changes and checkpoint restore.
        _, ledger["matched"] = _observe(state, ledger, items, target, recheck=True)
    direction = _digest(json.dumps(direction, sort_keys=True, default=str))
    if ledger.get("direction", direction) != direction:
        ledger.update(rounds=0, window=[], intervened=False)
        state.hook_state.pop("_refocus_after_stall", None)
    ledger["direction"] = direction
    evidence.initialise(ledger, items)
    evidence.revalidate(state, ledger)
    if not items and not ledger["rounds"] and not ledger.get("changes"):
        return
    key, pending, active = evidence.navigation(ledger)
    ledger["focus"] = key
    ledger["focus_paths"] = [
        item[field] for i in (ledger["issues"][key]["groups"] if key else [])
        for item in [items[i-1]] for field in ("source", "path")
        if isinstance(item.get(field), str)
    ]
    focus = [{"index": i, **{k: items[i-1][k][:240] for k in ("location", "path", "source", "check")
                              if isinstance(items[i-1].get(k), str)}} for i in active[:3]]
    # Preserve the way back to large checklists, not a copy of their text.
    # A named snapshot remains visible when earlier tool calls are archived.
    cursors = [{"file": name, **cursor} for name, ref in ledger.get("source_pages", [])
               if (cursor := read_progress.source_cursor(state, ref))]
    data = {"revision": evidence.snapshot(ledger, key),
            "summary": state.hook_state.get("_summary_coverage"),
            "item_count": len(items), "literal_matches": ledger["matched"],
            "unverified_count": len(pending), "unverified_examples": focus,
            "last_source_change_turn": ledger.get("changed_at"),
            "last_receipt": ledger.get("last_receipt")}
    message = ("返修定位。依照 focus 逐项核实，记录证据时用 record_revision_check。"
               "作者核对与独立审稿分别记录。"
               "逐字匹配只代表当前源码的局部变化。"
               "其余项需独立核实，已反驳或已处理的意见无需重复修改。")
    if active:
        index = active[0]
        passage = _edit_passage(state, items[index - 1], index, target, matched=index in ledger["matched"])
        from core.loop_hooks import include_supplement

        if passage and include_supplement(ctx.harness, _KEY):
            data["live_target"] = passage
    if cursors:
        data["historical_source_pages"] = cursors
        message += ("查清单时用 read_tool_result 和下方历史回执，field=content。"
                    "按意见编号或原文字串用 find 定位，续读用 next_offset。原件变动后须重读。")
    if (ledger["rounds"] >= _REVIEW_AFTER or ledger["intervened"]
            or ledger["window"][-2:] == [True, True]):
        message += ("已有多轮读取未观察到新的返修进展。聚焦一项，依据充分就修改并核对，"
                    "否则指明缺哪条证据、为何维持原文或需要委托方解决什么。不要为推进计数而改字。")
    framed = frame_payload(data, via="resources", source="revision observations")
    if "live_target" in framed:
        readers = ("read_file",) if passage["status"] == "reread_target" else ()
        ctx.require_slot(_KEY, evidence=json.dumps(framed["live_target"], ensure_ascii=False), tools=readers)
    return framework_notice(message + "\n" + json.dumps(framed, ensure_ascii=False))


def _milestones(records):
    """Use owner receipts for an evidenced rebuttal or an export. Reissuing
    the same opinion under a new ID cannot advance a revision a second time."""
    for record in records:
        value = record.get("result")
        if not isinstance(value, dict) or value.get("status") != "success":
            continue
        if record["name"] == "record_revision_check" and value.get("outcome") in evidence.CLOSED:
            yield "author_check", json.dumps([value["issue"], value["proof"]], sort_keys=True)
        if (
            record["name"] == "render_manuscript"
            and value.get("pdf_sha256")
            and value.get("source_revision")
        ):
            yield "compiled_revision", value["source_revision"]
        if record["name"] == "submit_manuscript":
            artifact = value.get("artifact") or {}
            revision = value.get("content_revision")
            if (revision and isinstance(artifact, dict)
                    and artifact.get("id") and not artifact.get("reused")):
                kind = "verified_rebuild" if value.get("rebuild_verified") else "registered_export"
                yield kind, revision
        if (record["name"] == "referee_review" and value.get("critique_artifact_id")
                and value.get("source_revision") and not value.get("reused_existing_observation")):
            for row in (value.get("revision_review") or {}).get("assessments") or []:
                if (row.get("disposition") in {"resolved", "withdrawn"} and row.get("references")
                        and row.get("prior_concern_hash")):
                    yield "reviewed_resolution", row["prior_concern_hash"]


async def observe(ctx):
    state = ctx.state
    ledger = state.hook_state.get(_KEY)
    if not ledger:
        return
    assignment = _assignment(state)
    if not assignment or ledger["identity"] != _digest(
        json.dumps(assignment[0], sort_keys=True, default=str)
    ):
        return
    _, items, target = assignment
    records = ctx.tool_call_records
    pages = ledger.setdefault("source_pages", [])
    pages[:] = [p for p in pages if read_progress.source_cursor(state, p[1])]
    for record in records:
        value = record.get("result")
        if (record["name"] not in {"read_file", "read_writing_source"}
                or not isinstance(value, dict) or value.get("status") != "success"
                or not value.get("content") or not value.get("path")):
            continue
        if ref := cached_receipt(state, record["name"], record.get("args")):
            pages[:] = [p for p in pages if p[1] != ref]
            pages.insert(0, [Path(value["path"]).name[:160], ref])
            del pages[3:]
    evidence.observe_receipts(state, ledger, records, ctx.turn)
    received = []
    for kind, identifier in _milestones(records):
        key = _digest(f"{kind}:{identifier}")
        if key not in ledger.setdefault("receipts", []):
            ledger["receipts"].append(key)
            received.append(kind)
    if received:
        receipt = {"turn": ctx.turn, "kinds": sorted(set(received)), "count": len(received)}
        state.append_transcript("revision_milestone_observed", **receipt)
        ledger.update(last_receipt=receipt, rounds=0, window=[], intervened=False)
    edits = [r for r in records if r["name"] in {"edit_file", "write_file"}]
    if edits:
        current, matched = _observe(state, ledger, items, target)
        paths = {r["result"].get("path") for r in edits if isinstance(r.get("result"), dict)
                 and r["result"].get("status") == "success"
                 and r["result"].get("replacements_made") != 0}
        changed = any(path in paths and digest not in ledger["seen"]
                      for path, digest in current.items())
        literal_groups = {i for i, item in enumerate(items, 1) if _literal(item)}
        exact_task = bool(items) and len(literal_groups) == len(items)
        advanced = changed and (not exact_task or len(matched) > ledger["best_matches"])
        ledger["matched"] = matched
        changed_paths = {p for p in paths if p in current and
                         current[p] != ledger.get("versions", {}).get(p)}
        ledger["versions"] = current
        evidence.revalidate(state, ledger)
        evidence.observe_changes(
            state, ledger, items, current, changed_paths, ctx.turn, literal_groups=literal_groups
        )
        if changed:
            ledger["seen"].extend(d for d in current.values() if d not in ledger["seen"])
        if advanced:
            ledger["best_matches"] = max(ledger["best_matches"], len(matched))
            ledger.update(changed_at=ctx.turn, rounds=0, window=[], intervened=False)
        state.append_transcript("revision_source_observed", turn=ctx.turn,
                                new_target_content=changed, advanced=advanced,
                                literal_matches=matched, items=len(items))
        if advanced:
            return
    if received:
        return
    # Reopening archived evidence is normal after a change or a refocus.
    # Once a full review interval has passed, measure novelty over the
    # assignment instead of treating each compaction as a fresh start.
    since_review = ledger["rounds"]
    if ledger["intervened"]:
        since_review -= ledger.get("refocused_at", 0)
    reads, repeats = read_progress.read_counts(
        state, records, ctx.delivered_reads, include_archived=since_review >= _REVIEW_AFTER,
    )
    if not reads:
        return
    ledger["read_stats"] = {"reads": reads, "repeats": repeats, "turn": ctx.turn}
    state.append_transcript(
        "revision_reads",
        **ledger["read_stats"],
        new_reads=reads - repeats,
        include_archived=since_review >= _REVIEW_AFTER,
    )
    ledger["rounds"] += 1
    window = ledger["window"]
    window.append(repeats * 2 > reads)
    del window[:-_WINDOW]
    repeated = len(window) == _WINDOW and sum(window) >= _REPEAT_THRESHOLD
    if not repeated and (ledger["rounds"] != _REVIEW_AFTER or ledger["intervened"]):
        return
    key, pending, _ = evidence.navigation(ledger)
    fact = {**work_progress.revision_report(state), "literal_matches": ledger["matched"],
            "unverified_count": len(pending), "unverified_indices": pending[:12],
            "items": len(items)}
    state.append_transcript("revision_progress_review", turn=ctx.turn, **fact)
    if not repeated:
        # New evidence can be necessary for a rebuttal. Keep it in view.
        return
    objective = f"优先核对 {key}。" if key else ""
    if ledger["intervened"]:
        detail = (f"共 {len(items)} 项，逐字匹配 {len(ledger['matched'])} 项。"
                  f"需另行核实的序号（最多列出 12 项）为 {pending[:12]}。" if items else "")
        text = ("返修未完成。收窄范围后仍反复读取同一批材料，未观察到新的返修进展。"
                + objective + detail + "已保留现有修改。请核对未决意见，"
                "补充具体证据位置或收窄为一项可核验的修改。")
        state.hook_state.setdefault("_loop_terminal", dict(
            status="failed", requested_by=_KEY, reason=text, final_text=text))
        return
    ledger.update(intervened=True, refocused_at=ledger["rounds"])
    window.clear()
    state.hook_state["_refocus_after_stall"] = True
    await supervision.notify(state, source="revision_progress", deliver_notice=True, fact={
        **fact, "question": (objective + "反复读取已见材料，未观察到新的返修进展。"
                              "请指明优先核对的一条意见及依据，或判断是否缺失证据。")})
