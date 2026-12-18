"""Full review is a coverage claim, distinct from indexing or a completed turn."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path


def scope_key(state):
    # Include the trusted worktree location. A copied workspace.json grants nothing.
    root = getattr(state, "project_worktree", None)
    identity = [
        getattr(state, "tenant_id", None),
        state.project_id,
        str(Path(root).resolve()) if root else None,
    ]
    if root:
        marker = Path(root) / ".research/workspace.json"
        if marker.is_symlink() or marker.parent.is_symlink():
            raise PermissionError("redirected workspace identity")
        try:
            raw = marker.read_bytes()
        except FileNotFoundError:
            pass  # Preserve the original personal CLI namespace byte-for-byte.
        else:
            meta = json.loads(raw)
            if (
                not isinstance(meta, dict)
                or type(meta.get("version")) is not int
                or meta["version"] != 1
                or meta.get("project_id") != state.project_id
                or not isinstance(meta.get("workspace_id"), str)
                or not meta["workspace_id"].strip()
                or meta["workspace_id"] != meta["workspace_id"].strip()
            ):
                raise ValueError("invalid workspace identity")
            identity.append(meta["workspace_id"])
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def manifest(state):
    return {
        f"{entity}/{row['id']}": row.get("revision", 0)
        for entity in ("claims", "concepts")
        for row in state.list_kb(entity, scope_filter="project")
    }


def prepare(state):
    if state.node_type != "_curator":
        return
    if (state.hook_state.get("node_inputs") or {}).get("mode") != "dreaming":
        return
    state.hook_state.pop("_review_inventory", None)
    try:
        state.hook_state["_review_scope"] = scope_key(state)
        state.hook_state["_review_inventory"] = manifest(state)
    except Exception as exc:
        state.append_transcript("review_inventory_error", error=type(exc).__name__)


def _page_complete(pages, key, revision, args, value):
    """Track only continuous UTF-8 byte ranges of one revision, in read order."""
    start = value.get("offset")
    total = value.get("total_bytes")
    page = value.get("record_json_page")
    if (
        args.get("kb_id") != value.get("kb_id")
        or args.get("entity") != value.get("entity")
        or value.get("revision") != revision
        or args.get("revision", revision) != revision
        or type(start) is not int
        or start != args.get("offset", 0)
        or start < 0
        or type(total) is not int
        or not isinstance(page, str)
        or not page
    ):
        return False
    if start and (args.get("revision") != revision or pages.get(key) != (start, total)):
        return False
    stop = start + len(page.encode("utf-8"))
    if stop < total and value.get("truncated") is True and value.get("next_offset") == stop:
        pages[key] = (stop, total)
    return stop == total and value.get("truncated") is False and value.get("next_offset") is None


def finish(state, calls):
    """Require a full current read, followed by a successful review scan, per target."""
    mode = (state.hook_state.get("node_inputs") or {}).get("mode")
    result = {"mode": mode, "review_scope": scope_key(state)}
    expected = state.hook_state.get("_review_inventory")
    if (
        mode != "dreaming"
        or not expected
        or state.hook_state.get("_review_scope") != result["review_scope"]
    ):
        return result
    seen, scanned, pages = set(), set(), {}
    for call in calls:
        args, value = call.get("args") or {}, call.get("result") or {}
        if not isinstance(value, dict) or value.get("status") != "success":
            continue
        if call.get("name") == "get_kb_record":
            key = f"{args.get('entity')}/{args.get('kb_id')}"
            if key not in expected:
                continue
            record = value.get("record")
            if isinstance(record, dict):
                if (
                    record.get("id") == args.get("kb_id")
                    and not value.get("truncated")
                    and not args.get("offset")
                    and record.get("revision", 0) == expected[key]
                ):
                    seen.add(key)
            elif _page_complete(pages, key, expected[key], args, value):
                seen.add(key)
        if call.get("name") == "curator_scan" and args.get("scan_type") == "mode3":
            key = f"{args.get('target_entity')}/{args.get('target_id')}"
            if key in seen:
                scanned.add(key)
    current = manifest(state)
    result["review_receipt"] = {
        "schema": 1,
        "inventory": expected,
        "reviewed": sorted(scanned),
        "unchanged": current == expected,
    }
    return result


def complete(summary):
    if not isinstance(summary, dict) or summary.get("node_type") != "_curator":
        return False
    if summary.get("status") != "completed" or summary.get("mode") != "dreaming":
        return False
    terminal = summary.get("loop_terminal") or {}
    if (
        not isinstance(terminal, dict)
        or terminal.get("kind") in ("failure", "cancelled", "suspended")
        or terminal.get("cause") in ("turn_cap", "max_turns")
    ):
        return False
    receipt = summary.get("review_receipt")
    if not isinstance(receipt, dict) or receipt.get("schema") != 1:
        return False
    expected = receipt.get("inventory")
    return bool(
        isinstance(expected, dict)
        and expected
        and receipt.get("unchanged") is True
        and sorted(expected) == receipt.get("reviewed")
    )
