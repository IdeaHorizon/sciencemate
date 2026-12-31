"""One measured request through paging, compaction, admission and reporting."""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from core import context_view, loop_hooks, summarizer as sm, tool_result_view
from core.agent_loop import run_loop
from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse, framework_notice
from core.state import State


class Model:
    model = "stable"
    context_window_tokens = 1_000_000

    def __init__(self, on_bind=None):
        self.binds = 0
        self.on_bind = on_bind

    async def for_request(self):
        self.binds += 1
        if self.on_bind and self.binds == 2:
            self.on_bind(self)
        return self

    async def chat(self, messages, **kwargs):
        self.messages = list(messages)
        return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})


def _history(body="stable result"):
    call = {"id": "a", "type": "function", "function": {"name": "list_artifacts", "arguments": "{}"}}
    return [
        LLMMessage("user", "stable input"),
        LLMMessage("assistant", "working", tool_calls=[call], reasoning_content="stable reasoning"),
        LLMMessage("tool", body, name="list_artifacts", tool_call_id="a"),
    ]


async def _run(tmp_path, messages, model, *, hooks=()):
    harness = NodeHarness(node_type="literature", system_prompt="test", context_window_from_model=True,
                          max_context_tokens=1_000_000, max_output_tokens=1024, loop_hooks=list(hooks))
    state = State.new("literature", tmp_path)
    result = await run_loop(harness, state, messages, model)
    assert result.status == "completed"
    events = [json.loads(line) for line in state.transcript_path.read_bytes().splitlines()]
    report, = [e for e in events if e["event"] == "context_window"]
    return harness, state, report


@pytest.mark.asyncio
async def test_unchanged_request_shares_projection_and_counts(tmp_path, monkeypatch):
    measured = []
    projected = []
    original = sm.estimate_text_tokens
    render = tool_result_view.project_tool_results

    def count(text):
        if text.startswith("stable "):
            measured.append(text)
        return original(text)

    def project(*args, **kwargs):
        projected.append(1)
        return render(*args, **kwargs)

    monkeypatch.setattr(sm, "estimate_text_tokens", count)
    monkeypatch.setattr(tool_result_view, "project_tool_results", project)
    await _run(tmp_path, _history(), Model())
    assert len(projected) == 1
    assert sorted(measured) == ["stable input", "stable reasoning", "stable result"]


@pytest.mark.asyncio
async def test_rebinding_sees_nested_mutation_in_measurement_and_report(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "_TIKTOKEN_ENC", False)
    messages = _history()

    def change(model):
        messages[1].tool_calls[0]["function"]["arguments"] = json.dumps({"query": "新" * 90})

    model = Model(change)
    harness, state, report = await _run(tmp_path, messages, model)
    assert "query" in model.messages[1].tool_calls[0]["function"]["arguments"]
    fresh = sm.context_window_report(harness, state, model.messages)
    assert report["effective_tokens"] == fresh["effective_tokens"]
    assert report["breakdown"] == fresh["breakdown"]


@pytest.mark.asyncio
async def test_narrower_model_reprojects_history_before_send(tmp_path):
    messages = _history("text " * 6000)

    def change(model):
        model.model = "narrow"
        model.context_window_tokens = 32_000

    model = Model(change)
    harness, state, report = await _run(tmp_path, messages, model)
    tool = next(m for m in model.messages if m.role == "tool")
    assert json.loads(tool.content)["result_page"]["truncated"]
    assert report["window"] == 32_000
    assert report["breakdown"] == sm.context_window_report(harness, state, model.messages)["breakdown"]


@pytest.mark.asyncio
async def test_paged_result_rechecks_receipt_after_live_binding(tmp_path, monkeypatch):
    messages = _history("payload " * 4000)
    current = ["first"]

    def get_receipt(self, message):
        return current[0]

    monkeypatch.setattr(context_view.ContextView, "archive_tool_message", get_receipt)
    model = Model(lambda _: current.__setitem__(0, "after-binding"))
    model.context_window_tokens = 32_000
    await _run(tmp_path, messages, model)
    tool = next(m for m in model.messages if m.role == "tool")
    assert json.loads(tool.content)["result_page"]["result_ref"] == "after-binding"


@pytest.mark.asyncio
async def test_owner_hook_cannot_leave_stale_counts_when_it_edits_an_external_reference(tmp_path, monkeypatch):
    messages = _history()

    def edit(ctx, slot):
        messages[1].tool_calls[0]["function"]["arguments"] = json.dumps({"query": "token " * 300})
        return None

    hook = loop_hooks.LoopHook(
        "external", context_slot="external",
        on_turn_start=lambda ctx: replace(framework_notice("slot"), context_slot="external"),
        project_final_request=edit,
    )
    monkeypatch.setitem(loop_hooks._HOOKS, hook.name, hook)
    model = Model()
    harness, state, report = await _run(tmp_path, messages, model, hooks=[hook.name])
    assert "query" in model.messages[1].tool_calls[0]["function"]["arguments"]
    assert report["est_tokens"] == sm.estimate_tokens(model.messages)
    assert report["breakdown"] == sm.context_window_report(harness, state, model.messages)["breakdown"]


@pytest.mark.asyncio
async def test_page_without_a_durable_receipt_is_not_reused_at_dispatch(tmp_path, monkeypatch):
    # The archive can become available between preflight and final dispatch.
    receipts = iter([None, None, "confirmed"])
    monkeypatch.setattr(context_view.ContextView, "archive_tool_message",
                        lambda self, message: next(receipts, "confirmed"))
    model = Model()
    model.context_window_tokens = 32_000
    await _run(tmp_path, _history("payload " * 4000), model)
    tool = next(m for m in model.messages if m.role == "tool")
    assert json.loads(tool.content)["result_page"]["result_ref"] == "confirmed"
