"""Keep point-in-time manual advice out of durable facts and stale requests.

Only local message provenance and known, top-level tool fields establish
ownership. Never infer an ID or revision from arbitrary prose in a lesson.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, replace

from . import memory as M
from .llm import framework_notice, framework_notice_body, is_framework_notice
from .memory_delivery import (
    MANUAL_PREFIXES,
    TOOL_BRIEF_FIELD,
    TOOL_BRIEF_INTRO,
    current_brief,
    manual_selection,
)
from .project_file_evidence import fresh_source_digests

_BRIEF_PREFIX = re.compile(
    re.escape(TOOL_BRIEF_INTRO) + r"\n· \[mem_[a-f0-9]{16} rev=[1-9][0-9]*\] "
)
_LEGACY_BRIEF_PREFIX = "📕 这个工具上次咬过人\n· "
_EXPLICIT_READS = {"memory_recall", "memory_note", "memory_review"}
_HISTORY = "历史手册回执，条目可能已变化。请先核对现行修订。"


def tool_facts(payload):
    """Only the original tool data belongs in the read cache and derived views."""
    hint = payload.get(TOOL_BRIEF_FIELD)
    if isinstance(hint, str) and (
        _BRIEF_PREFIX.match(hint) or hint.startswith(_LEGACY_BRIEF_PREFIX)
    ):
        return {k: v for k, v in payload.items() if k != TOOL_BRIEF_FIELD}
    return payload


@dataclass(frozen=True)
class _Receipt:
    hint: str | None
    facts: str
    revisions: tuple[tuple[str, int], ...]

    def historical(self, warning: str) -> str:
        # Preserve the actual fields, including offsets and verbatim historical
        # content. No field supplied by the tool can be overwritten.
        # _decode already checked that facts is a nonempty object. Put the
        # warning before the excerpt and retain the tool's exact original bytes.
        return (
            '{"manual_history": '
            + json.dumps(warning, ensure_ascii=False)
            + ", "
            + self.facts.lstrip()[1:]
        )


def _decode(name, text):
    if name not in _EXPLICIT_READS and TOOL_BRIEF_FIELD not in text:
        return None
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    rows = ()
    if payload.get("status") == "success" and "manual_history" not in payload:
        if name == "memory_recall" and isinstance(payload.get("manual"), list):
            rows = payload["manual"]
        elif name in ("memory_note", "memory_review") and payload.get("action") != "retract":
            # A withdrawal receipt confirms removal. It asserts no live lesson.
            rows = [payload.get("entry", payload)]
    revisions = tuple(
        (row["id"], row["revision"])
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and row["id"].startswith("mem_")
        and type(row.get("revision")) is int
    )
    facts = tool_facts(payload)
    if facts is not payload:
        return _Receipt(payload[TOOL_BRIEF_FIELD], json.dumps(facts, ensure_ascii=False), revisions)
    if revisions:
        return _Receipt(None, text, revisions)
    return None


def excerpt_source(name, text):
    """A plain-text excerpt cannot be revalidated or reliably edited later."""
    parsed = _decode(name, text)
    if not parsed:
        return text
    return parsed.historical(_HISTORY) if parsed.revisions else parsed.facts


def _receipts(state, messages):
    """Reuse exact parses for one bounded working set, never a validity decision."""
    previous = getattr(state, "_manual_receipts", {})
    keep = {}
    remaining = 8 * 1024 * 1024
    for i, message in enumerate(messages):
        text = message.content
        if message.role != "tool" or message.origin != "tool" or not isinstance(text, str):
            continue
        key = message.name, text
        receipt = previous[key] if key in previous else _decode(message.name, text)
        if key not in keep and len(keep) < 4096:
            cost = sys.getsizeof(text)
            if receipt and receipt.facts is not text:
                cost += sys.getsizeof(receipt.facts)
            if cost <= remaining:
                keep[key] = receipt
                remaining -= cost
        if receipt:
            yield i, message, receipt
    if hasattr(state, "__dict__"):
        state._manual_receipts = keep


@fresh_source_digests()
def project_manual(state, messages, harness=None):
    """Revalidate outgoing advice, including cached reads and restored history.

    Without a harness (summary, excerpt or final handoff), only source facts
    survive. The view preserves coordinates for request replay.
    """
    from .loop_hooks import include_supplement

    enabled = harness is not None and include_supplement(harness, "memory_onboarding")
    receipts = list(_receipts(state, messages))
    ids = {key for _, _, receipt in receipts for key, _ in receipt.revisions}
    active = (
        {(e.entry_id, e.revision) for e in M.manual_entries(state, entry_ids=ids)}
        if ids and state
        else set()
    )
    briefs = {}
    changes = {}
    for i, m, receipt in receipts:
        if receipt.hint and enabled and m.name and m.name not in briefs:
            briefs[m.name] = current_brief(state, m.name)
        text = m.content
        if receipt.hint and receipt.hint != briefs.get(m.name):
            text = receipt.facts
        stale = [f"{key}@{rev}" for key, rev in receipt.revisions if (key, rev) not in active]
        if stale:
            text = receipt.historical(
                "已失效，仅供追溯。请重新核对 " + "、".join(stale) if state else _HISTORY
            )
        if text != m.content:
            changes[i] = replace(m, content=text)

    current = None
    for i, m in enumerate(messages):
        if not is_framework_notice(m):
            continue
        if (
            m.context_slot == "memory_manual"
            or not m.context_slot
            and framework_notice_body(m).startswith(MANUAL_PREFIXES)
        ):
            if enabled and current is None:
                tools = [str(getattr(t, "name", t)) for t in harness.tools]
                current = manual_selection(state, harness.node_type, tools).body
            if current and current == framework_notice_body(m):
                continue
            body = "手册线索已移出本轮，请核实最新原件。"
        elif m.context_slot == "tool_findings" and TOOL_BRIEF_FIELD in (m.content or ""):
            # Migrate from structured cache entries. Never guess a substring
            # boundary in a pre-upgrade ledger of truncated JSON lines.
            from .tool_call_cache import findings_digest

            body = (findings_digest(state) if state else None) or "请查阅原始工具回执。"
        else:
            continue
        changes[i] = replace(framework_notice(body), context_slot=m.context_slot)
    if not changes:
        return messages
    view = list(messages)
    for i, message in changes.items():
        view[i] = message
    return view
