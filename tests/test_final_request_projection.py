"""A final provider view is disposable, shrinking, and cannot admit/veto work."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json

import pytest

from core import loop_hooks
from core.agent_loop import digest_messages, run_loop
from core.conversation_store import apply_context_patch, msg_to_jsonable, unresolved_tool_calls
from core.harness import NodeHarness, SummarizerConfig
from core.llm import LLMMessage, LLMResponse, framework_notice
from core.loop_hooks import HookContext, LoopHook, project_final_request
from core.state import State


def _slot(text="Original source wording. " * 300):
    return replace(framework_notice(text), context_slot="owned_source")


def test_projection_cannot_edit_caller_tool_owner_or_the_old_full_slot(tmp_path):
    state = State.new("literature", tmp_path)
    caller = LLMMessage(role="user", content="Exact user request")
    intent = LLMMessage(role="assistant", tool_calls=[{"id": "original-owner", "type": "function",
                        "function": {"name": "execute_python", "arguments": '{"code":"one effect"}'}}])
    uncertain = LLMMessage(role="tool", tool_call_id="original-owner", name="execute_python",
                           content='{"outcome":"unknown","do_not_resubmit":true}')
    full = _slot()
    messages = [caller, intent, uncertain, full]
    before = [msg_to_jsonable(m) for m in messages]

    def local_projection(ctx, slot):
        # Even accidental inspection-time mutation affects only isolated copies.
        ctx.messages[0].content = "MUTATED USER"
        ctx.messages[1].tool_calls[0]["function"]["arguments"] = "MUTATED TOOL"
        return replace(slot, content="Source remains in the original tool body.")

    hook = LoopHook("owned", context_slot="owned_source", project_final_request=local_projection)
    projected = project_final_request([hook], HookContext(NodeHarness("literature"), state, messages, 1))
    assert [msg_to_jsonable(m) for m in messages] == before
    assert [msg_to_jsonable(m) for m in projected[:-1]] == before[:-1]
    assert projected[-1].content != full.content and full.content == before[-1]["content"]
    assert unresolved_tool_calls(projected) == unresolved_tool_calls(messages) == {"original-owner": "execute_python"}
    assert len(projected) == len(messages)


@pytest.mark.parametrize("mode", ["exception", "expanded", "wrong_slot", "wrong_role", "list", "empty"])
def test_failed_or_nonshrinking_projection_keeps_the_full_request(tmp_path, mode):
    state = State.new("literature", tmp_path)
    full = _slot()
    messages = [LLMMessage(role="user", content="request"), full]
    def projection(_ctx, slot):
        if mode == "exception":
            raise RuntimeError("observation unavailable")
        if mode == "expanded":
            return replace(slot, content=slot.content * 2)
        if mode == "wrong_slot":
            return replace(slot, content="small", context_slot="another_owner")
        if mode == "wrong_role":
            return replace(slot, content="small", role="system")
        if mode == "list":
            return []
        return replace(slot, content="")
    hook = LoopHook("owned", context_slot="owned_source", project_final_request=projection)
    assert project_final_request([hook], HookContext(NodeHarness("literature"), state, messages, 1)) is messages
    assert "_loop_terminal" not in state.hook_state


@pytest.mark.asyncio
@pytest.mark.parametrize("journal_failure", [False, True])
async def test_actual_loop_measures_and_journals_the_request_view_without_changing_canonical_state(tmp_path, monkeypatch, journal_failure):
    from core import summarizer as sm
    state = State.new("literature", tmp_path)
    full = _slot()
    hook = LoopHook("final_view_test", context_slot="owned_source",
                    on_turn_start=lambda ctx: full,
                    project_final_request=lambda ctx, slot: replace(slot, content="Original data is still available in its tool result."))
    monkeypatch.setitem(loop_hooks._HOOKS, hook.name, hook)
    h = NodeHarness(node_type="literature", loop_hooks=[hook.name], max_turns=2,
                    summarizer=SummarizerConfig(enabled=False))
    h.max_context_tokens = 100000
    h.max_output_tokens = 1000
    seen = []
    class Model:
        async def chat(self, messages, **kwargs):
            seen.append(deepcopy(messages))
            return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})
    append = state.append_transcript
    def write(event, **facts):
        if journal_failure and event == "final_request_projection":
            raise OSError("optional projection journal unavailable")
        append(event, **facts)
    monkeypatch.setattr(state, "append_transcript", write)
    result = await run_loop(h, state, [LLMMessage(role="user", content="Do the task.")], Model())
    assert result.status == "completed" and len(seen) == 1
    canonical_slot = next(m for m in result.messages if m.context_slot == "owned_source")
    sent_slot = next(m for m in seen[0] if m.context_slot == "owned_source")
    assert canonical_slot.content == full.content
    assert (sent_slot.content == full.content) is journal_failure
    records = [json.loads(line) for line in state.transcript_path.read_text().splitlines()]
    request = next(r for r in records if r["event"] == "llm_request")
    window = next(r for r in records if r["event"] == "context_window")
    assert request["request_digest"] == digest_messages(seen[0])[1]
    assert window["request_digest"] == request["request_digest"]
    assert window["est_tokens"] == sm.estimate_tokens(seen[0])
    # Replay canonical changes separately from the one-request projection.
    canonical, projected = [], None
    for record in records:
        if record["event"] == "loop_seed":
            from core.conversation_store import jsonable_to_msg
            canonical = [jsonable_to_msg(m) for m in record["messages"]]
        elif record["event"] == "context_rendered":
            canonical = apply_context_patch(canonical, record["splices"])
        elif record["event"] == "hook_injection":
            from core.conversation_store import jsonable_to_msg
            canonical.extend(jsonable_to_msg(m) for m in record["messages"])
        elif record["event"] == "final_request_projection":
            assert record["request_only"] and digest_messages(canonical)[1] == record["canonical_digest"]
            projected = apply_context_patch(canonical, record["splices"])
        elif record["event"] == "llm_request":
            assert digest_messages(projected if projected is not None else canonical)[1] == record["request_digest"]
            assert next(m for m in canonical if m.context_slot == "owned_source").content == full.content


def test_legacy_hook_without_the_optional_projector_does_not_block_a_request(tmp_path):
    from types import SimpleNamespace
    state = State.new("literature", tmp_path)
    messages = [_slot()]
    old_hook = SimpleNamespace(name="old_hook", context_slot="owned_source")
    assert project_final_request([old_hook], HookContext(NodeHarness("literature"), state, messages, 1)) is messages
