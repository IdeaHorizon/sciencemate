"""One-turn evidence requirements at the last local request boundary.

Nothing here grants a tool or writes a long-term fact. A notification watermark
can suppress a duplicate event, but cannot satisfy a requirement in this view.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass, field, replace

from .llm import LLMMessage, is_framework_notice, is_primary_input


_DIGEST_FIELDS = ("role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content")


def digest_messages(messages: list) -> tuple[int, str]:
    """Provider-facing message fields only, excluding local rendering identity.

    canonical 序列化 + sha256。任何一层想核对"模型到底收到了什么"，
    用同一个函数算，别各自近似（同一个问题一个真相源）。"""
    canon = json.dumps(
        [{k: getattr(m, k, None) for k in _DIGEST_FIELDS} for m in messages],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    raw = canon.encode("utf-8")
    return len(raw), hashlib.sha256(raw).hexdigest()


class MissingContext(Exception):
    """Missing mechanical prerequisites. Never put evidence text in a diagnostic."""


@dataclass(frozen=True)
class Requirement:
    slot: str
    evidence: str = field(default="", repr=False)
    tools: tuple[str, ...] = ()

    def satisfied(self, message: LLMMessage) -> bool:
        return (
            isinstance(message.content, str)
            and bool(message.content.strip())
            and self.evidence in message.content
        )


def _sources(messages):
    """Collect ordered primary inputs and the positions of owned views in one pass."""
    primary, positions = [], {}
    for index, m in enumerate(messages):
        if is_primary_input(m):
            primary.append(
                (m.origin, m.role, m.context_slot, m.content, m.tool_call_id, m.tool_calls)
            )
        elif m.context_slot and is_framework_notice(m):
            positions.setdefault(m.context_slot, []).append(index)
    return primary, positions


@dataclass(frozen=True)
class DecisionContext:
    primary: list = field(repr=False)
    rules: str = field(repr=False)
    opening: str | None = field(repr=False)
    needs: tuple[Requirement, ...]
    offered: frozenset[str]
    originals: dict[str, LLMMessage] = field(repr=False)

    @classmethod
    def capture(cls, ctx, tools):
        """Freeze sources after the owners refresh their views, before any paging."""
        primary, positions = _sources(ctx.messages)
        needs = tuple(ctx.requirements)
        originals = {}
        for need in needs:
            indexes = positions.get(need.slot, ())
            if len(indexes) != 1 or not need.satisfied(ctx.messages[indexes[0]]):
                raise MissingContext("required_source_unavailable")
            if need.tools and not any(t["function"]["name"] in need.tools for t in tools):
                raise MissingContext("required_reader_unavailable")
            originals[need.slot] = replace(ctx.messages[indexes[0]])
        if any(not isinstance(row[3], (str, type(None))) or row[5] for row in primary):
            primary = deepcopy(primary)
        rules = ctx.state.hook_state.get("_memory_constitution_text", "")
        # A detached caller may run a loop without an opening system message.
        # Never treat a literal quote in the conversation as the project policy.
        opening = None
        if (
            ctx.harness.node_type == "editor"
            or not ctx.messages
            or ctx.messages[0].role != "system"
        ):
            rules = ""
        else:
            from .memory_delivery import CONSTITUTION_HEADING, constitution_span

            opening = ctx.messages[0].content or ""
            if CONSTITUTION_HEADING in opening:
                span = constitution_span(ctx.state, opening)
                if span is None or opening[slice(*span)] != rules:
                    raise MissingContext("project_rules_unbound")
        return cls(primary, rules, opening, needs, frozenset(positions), originals)

    def restore(self, ctx) -> bool:
        """Restore only required snapshots removed by a compactor, before re-budgeting."""
        if not self.originals:
            return False
        present = {
            m.context_slot for m in ctx.messages if m.context_slot and is_framework_notice(m)
        }
        missing = [m for name, m in self.originals.items() if name not in present]
        if not missing:
            return False
        from .conversation_store import render_context_change

        render_context_change(
            ctx.state,
            ctx.messages,
            [*ctx.messages, *missing],
            turn=ctx.turn,
            source="required_evidence",
        )
        return True

    def verify(self, messages):
        """A disposable shortening may be undone, never promoted to a new source."""
        primary, positions = _sources(messages)
        if self.primary != primary:
            raise MissingContext("primary_input_changed")
        if self.opening is not None and (
            not messages
            or messages[0].role != "system"
            or (messages[0].content or "") != self.opening
            or self.rules not in self.opening
        ):
            raise MissingContext("project_rules_missing")
        view = messages
        restored = []
        for need in self.needs:
            indexes = positions.get(need.slot, ())
            if len(indexes) != 1:
                raise MissingContext("required_slot_unavailable")
            index = indexes[0]
            original = self.originals[need.slot]
            if not need.satisfied(view[index]) or (not need.evidence and view[index] != original):
                if view is messages:
                    view = list(messages)
                view[index] = self.originals[need.slot]
                restored.append(need.slot)
        # Only stable channel names and message coordinates leave this boundary.
        # The request digest anchors them to the actual rendered payload.
        report = {
            "primary": len(self.primary),
            "project_rules": bool(self.rules),
            "required": sorted(self.originals),
            "slots": {k: v for k, v in positions.items() if ":" not in k},
            "omitted": sorted(k for k in self.offered - positions.keys() if ":" not in k),
            "restored": restored,
        }
        return view, report


def finalize_request(ctx, hooks, preparation, decision, tool_view, output_tokens):
    """Commit one reconstructable request. Paging, slot ownership and budgets agree."""
    from . import loop_hooks
    from .context_lifecycle import RequestContext, project_long_request
    from .conversation_store import msg_to_jsonable
    from .manual_receipts import project_manual

    messages = ctx.messages
    request_ctx = replace(ctx, messages=tool_view)
    projected = loop_hooks.place_background_snapshots(
        hooks, loop_hooks.project_final_request(hooks, request_ctx)
    )
    # An owner may have changed a nested value through an external reference.
    usage = (
        preparation.usage
        if projected is tool_view
        and not any(callable(getattr(h, "project_final_request", None)) for h in hooks)
        else None
    )
    projected = project_long_request(
        ctx.harness, ctx.state, projected, output_tokens=output_tokens, usage=usage
    )
    # A file or an entry can change across the awaits between turn start
    # and dispatch. Verify the actual outgoing copy, even for reused reads.
    projected, coverage = decision.verify(project_manual(ctx.state, projected, ctx.harness))
    size, digest = digest_messages(projected)
    if projected is not messages:
        try:
            ctx.state.append_transcript(
                "final_request_projection",
                turn=ctx.turn,
                request_only=True,
                canonical_digest=digest_messages(messages)[1],
                request_digest=digest,
                splices=[
                    {"start": i, "delete": 1, "messages": [msg_to_jsonable(after)]}
                    for i, (before, after) in reversed(list(enumerate(zip(messages, projected))))
                    if before != after
                ],
            )
        except Exception:
            # A canonical fallback is safe only if it was budgeted and verified.
            if tool_view is not messages:
                raise
            projected, coverage = decision.verify(project_manual(ctx.state, messages, ctx.harness))
            if projected is not messages:
                raise
            size, digest = digest_messages(messages)
    measured = RequestContext.measure(
        ctx.harness,
        ctx.state,
        projected,
        output_tokens=output_tokens,
        usage=usage if projected is tool_view else None,
    )
    return projected, measured, size, digest, coverage


class RenderCheckpoint:
    """Transaction for a rendered view and the cursors that describe that view.

    Never rewind permissions, observations, execution receipts or external work.
    A committed compaction establishes a new checkpoint with its own cursors.
    """

    def __init__(self, ctx, hooks):
        self.messages = list(ctx.messages)
        keys = {key for hook in hooks for key in getattr(hook, "render_state", ())}
        # Research iteration is presented directly by the coordinator, before hooks.
        if ctx.state.node_type in {"_orchestrator", "analysis"}:
            keys.add("_research_insights")
        state = ctx.state.hook_state
        self.keys = keys
        self.cursors = {k: state[k] for k in keys if k in state}

    def rollback(self, ctx, source):
        from .conversation_store import render_context_change

        render_context_change(ctx.state, ctx.messages, self.messages, turn=ctx.turn, source=source)
        # These keys are replace-on-write. Invalidate the ephemeral iteration
        # cache so it reads the latest goal and permissions on retry.
        for key in self.keys - self.cursors.keys():
            ctx.state.hook_state.pop(key, None)
        ctx.state.hook_state.update(self.cursors)
        ctx.state._iteration_revision = None
