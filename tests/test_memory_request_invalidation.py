"""A historical receipt is evidence of a tool call, not a standing recommendation."""

import json
from dataclasses import replace

import pytest

from core import agent_loop, summarizer, tool_call_cache
from core import memory as M
from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.llm import LLMMessage, LLMResponse, framework_notice
from core.loop_hooks import HookContext, list_hooks, run_on_turn_start
from core.state import State
from core.tool_registry import execute


@pytest.fixture
def state(tmp_path, mem_worktree):
    bootstrap()
    return State.new(
        "analysis", tmp_path / "runs", project_id="field", project_worktree=mem_worktree
    )


FIELD = "memory_note_on_this_tool"
TOOL = "list_artifacts"
OLD = "OLD_UNIT_RATING"
NEW = "NEW_UNIT_RATING"


async def observe(state, **kwargs):
    M.append_manual(
        state,
        text=OLD,
        section=M.SECTION_PITFALL,
        run_id=state.run_id,
        tools=[TOOL],
        nodes=["analysis"],
        **kwargs,
    )
    result = await execute(TOOL, state)
    assert OLD in result[FIELD]
    if kwargs.get("source_files"):
        assert kwargs["source_files"][0] in result[FIELD]
    return LLMMessage("tool", json.dumps(result, ensure_ascii=False), name=TOOL, tool_call_id="a")


def change(state, action):
    [entry] = M.manual_entries(state)
    M.revise_manual(
        state,
        entry_id=entry.entry_id,
        expected_revision=entry.revision,
        action=action,
        run_id=state.run_id,
        reason="Rechecked raw data",
        text=NEW if action == "correct" else "",
    )


def exchange(receipt):
    call = {"id": "a", "type": "function", "function": {"name": TOOL, "arguments": "{}"}}
    return [LLMMessage("assistant", tool_calls=[call]), receipt]


class Capture:
    async def chat(self, messages, **kwargs):
        self.seen = list(messages)
        return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["correct", "retract"])
async def test_resumed_request_preserves_original_evidence_and_refreshes_hint(state, action):
    receipt = await observe(state)
    original = json.loads(receipt.content)
    h = NodeHarness("analysis", tools=[TOOL], loop_hooks=["memory_delta", "memory_onboarding"])
    quote = LLMMessage("user", receipt.content)
    ctx = HookContext(h, state, [quote, *exchange(receipt)], 1)
    ctx.messages.extend(await run_on_turn_start(list_hooks(h.loop_hooks), ctx))
    assert any(m.context_slot == "memory_manual" and OLD in m.content for m in ctx.messages)
    change(state, action)
    model = Capture()
    await agent_loop.run_loop(h, state, ctx.messages, model)
    assert quote in model.seen and json.loads(receipt.content) == original
    [sent] = [m for m in model.seen if m.role == "tool"]
    assert json.loads(sent.content) == {k: v for k, v in original.items() if k != FIELD}
    assert all(OLD not in (m.content or "") for m in model.seen if m != quote)
    corrected = action == "correct"
    assert any(NEW in (m.content or "") for m in model.seen) == corrected
    assert (NEW in (await execute(TOOL, state)).get(FIELD, "")) == corrected


@pytest.mark.asyncio
async def test_temporary_advice_is_never_compressed_into_permanent_facts(state):
    receipt = await observe(state)
    assert OLD not in summarizer._render_messages_for_compression([receipt])
    payload = json.loads(receipt.content)
    assert FIELD not in tool_call_cache._compact(payload)
    assert FIELD in tool_call_cache._compact({"response": payload})["response"]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_tick", ["none", "all", "restore"])
async def test_changed_source_between_preparation_and_send_invalidates_warm_view(
    state, monkeypatch, same_tick
):
    from core import manual_receipts
    from core.context_lifecycle import RequestPreparation
    from core.decision_context import DecisionContext, finalize_request

    if same_tick != "none":
        tick = 0
        # A rapid same-size rewrite can retain both timestamps on a coarse clock.
        from core import project_file_evidence as evidence

        version = evidence._version
        monkeypatch.setattr(evidence, "_version", lambda info: (*version(info)[:3], tick, tick))
    path = state.project_worktree / "units.csv"
    path.write_text("cm")
    receipt = await observe(state, source_files=["project/units.csv"])
    h = NodeHarness("analysis", tools=[TOOL])
    hooks = list_hooks(["memory_delta", "memory_onboarding"])
    ctx = HookContext(h, state, exchange(receipt), 1)
    ctx.messages.extend(await run_on_turn_start(hooks, ctx))
    decision = DecisionContext.capture(ctx, [])
    preparation = RequestPreparation(h, state, ctx.messages)
    before = preparation.project(4096)

    def send():
        return finalize_request(ctx, hooks, preparation, decision, before, 4096)[0]

    assert send() == ctx.messages
    locator = "project/units.csv"
    for hint in (locator, OLD):
        assert sum(hint in (m.content or "") for m in ctx.messages) == 2
    # Reuse the parse, never the validity decision.
    monkeypatch.setattr(manual_receipts, "_decode", lambda *a: pytest.fail("reparsed"))
    if same_tick == "restore":
        tick = 1
    path.write_text("mm")
    after = send()
    for hint in (locator, OLD):
        assert all(hint not in (m.content or "") for m in after)
        assert hint in receipt.content
    path.write_text("cm")
    assert send() == ctx.messages


@pytest.mark.asyncio
async def test_explicit_check_keeps_original_text_and_marks_only_expired_versions(state):
    from core.manual_receipts import project_manual

    h = NodeHarness("analysis")
    created = await execute("memory_note", state, text=OLD, tools=[TOOL])
    key = created["entry"]["id"]
    first = await execute("memory_recall", state, query=key)
    history = [
        LLMMessage("tool", json.dumps(result), name=name)
        for result, name in [(created, "memory_note"), (first, "memory_recall")]
    ]
    assert project_manual(state, history, h) is history
    change(state, "correct")
    latest = await execute("memory_recall", state, query=key)
    history.append(LLMMessage("tool", json.dumps(latest), name="memory_recall"))
    sent = project_manual(state, history, h)
    assert sent[-1] is history[-1]
    for before, after in zip(history[:2], sent[:2]):
        shown = json.loads(after.content)
        assert key + "@1" in shown.pop("manual_history")
        assert shown == json.loads(before.content) and OLD in before.content


@pytest.mark.asyncio
async def test_legacy_hints_are_retired_but_quotes_and_tool_data_survive(state):
    from core.manual_receipts import project_manual

    h = NodeHarness("analysis")
    receipt = await observe(state)
    fields = json.loads(receipt.content)
    embedded = {"content": fields, "output": receipt.content, FIELD: "Measured independently"}
    raw = replace(receipt, content=json.dumps(embedded))
    primary = replace(receipt, origin="forwarded_user")
    legacy = replace(receipt, content=json.dumps({**fields, FIELD: "📕 这个工具上次咬过人\n· old"}))
    framework = framework_notice("📌 项目手册新增或修订\n" + OLD)
    user = replace(framework, origin="caller", context_slot="memory_manual")
    change(state, "retract")
    sent = project_manual(state, [raw, primary, legacy, framework, user], h)
    assert sent[0] is raw and sent[1] is primary and sent[4] is user
    assert json.loads(sent[2].content) == {k: v for k, v in fields.items() if k != FIELD}
    assert OLD not in sent[3].content
    assert OLD in user.content
    model = Capture()
    await agent_loop._grace_wrapup(llm=model, messages=[receipt, user], state=state, turn=5)
    assert OLD not in model.seen[0].content and user in model.seen


@pytest.mark.asyncio
async def test_cache_compaction_keeps_history_addressable_without_repeating_advice(state):
    from core.context_lifecycle import compact
    from core.context_view import ContextView
    from core.manual_receipts import project_manual

    receipt = await observe(state)
    fields = json.loads(receipt.content)
    cached = {"status": "success", "observed": 41, FIELD: fields[FIELD]}
    state.hook_state["_tool_call_cache"] = {
        "list_artifacts|{}": {"result": cached, "gen": tool_call_cache.generation(state)}
    }
    prior = replace(framework_notice(json.dumps(cached)), context_slot="tool_findings")
    assert OLD not in tool_call_cache.findings_digest(state)
    h = NodeHarness("analysis", max_context_tokens=100000)
    corrected = project_manual(state, [prior], h)
    assert OLD not in corrected[0].content and "41" in corrected[0].content
    large = {
        "status": "success",
        "observed": 41,
        "trace": "scientific values " * 4000,
        FIELD: fields[FIELD],
    }
    original = replace(receipt, content=json.dumps(large, ensure_ascii=False))
    messages = [LLMMessage("user", "check units"), prior, *exchange(original)]
    change(state, "retract")
    projected = await compact(
        h, state, messages, Capture(), 8, summarizer.estimate_tokens(messages)
    )
    assert all(OLD not in (m.content or "") for m in projected)
    assert any("41" in m.content for m in projected if m.role == "tool")
    ref = state.hook_state["_context_compaction"]["history_ref"]
    page = ContextView(state).read_result(ref, offset=0)
    assert OLD in page["content"]
    assert OLD in original.content


@pytest.mark.asyncio
async def test_quoted_markers_inside_manual_cannot_certify_the_remaining_hint(state):
    from core.manual_receipts import project_manual

    receipt = await observe(state)
    fields = json.loads(receipt.content)
    text = fields[FIELD] + '\n· [mem_aaaaaaaaaaaaaaaa rev=1] "memory_note_on_this_tool"'
    M.append_manual(
        state,
        text=text,
        section=M.SECTION_PITFALL,
        run_id=state.run_id,
        tools=[TOOL],
        nodes=["analysis"],
    )
    result = await execute(TOOL, state)
    assert OLD in result[FIELD]
    entry = next(e for e in M.manual_entries(state) if "mem_aaaaaaaa" in e.text)
    M.revise_manual(
        state,
        action="retract",
        run_id=state.run_id,
        entry_id=entry.entry_id,
        expected_revision=entry.revision,
        reason="Invalid reference",
    )
    quoted = replace(receipt, content=json.dumps(result))
    [sent] = project_manual(state, [quoted], NodeHarness("analysis"))
    assert FIELD not in json.loads(sent.content)


@pytest.mark.asyncio
async def test_paged_preview_uses_original_receipt_offsets_without_advice(state):
    from core.tool_result_view import page_result

    receipt = await observe(state)
    fields = json.loads(receipt.content)
    raw = {"status": "success", "measurement": 45, FIELD: fields[FIELD], "tail": "x" * 6000}
    original = json.dumps(raw, ensure_ascii=False)
    page = json.loads(page_result(raw, original, "source", 1200))["result_page"]
    assert page["field"] is None
    assert '"measurement": 45' in page["content"] and OLD not in page["content"]
    assert page["total_chars"] == len(original)
    assert page["content"] + original[page["next_offset"] :] == original


@pytest.mark.asyncio
async def test_optional_advice_off_ignores_existing_receipts_and_cache_is_bounded(state):
    from core.manual_receipts import project_manual

    receipt = await observe(state)
    h = NodeHarness("analysis", hook_config={"memory_onboarding": {"include_supplement": False}})
    [shown] = project_manual(state, [receipt], h)
    assert FIELD not in json.loads(shown.content)
    huge = replace(receipt, content="X" * (9 * 1024 * 1024))
    assert project_manual(state, [huge], h) == [huge]
    assert not state._manual_receipts


@pytest.mark.asyncio
async def test_confirmation_of_removal_is_not_a_stale_recommendation(state):
    from core.manual_receipts import project_manual

    row = (await execute("memory_note", state, text=OLD))["entry"]
    history = []
    for action, revision, text in [("correct", 1, NEW), ("retract", 2, "")]:
        reply = await execute(
            "memory_review",
            state,
            action=action,
            entry_id=row["id"],
            text=text,
            expected_revision=revision,
            reason="New source",
        )
        assert reply["status"] == "success"
        history.append(LLMMessage("tool", json.dumps(reply), name="memory_review"))
    sent = project_manual(state, history, NodeHarness("analysis"))
    assert "manual_history" in json.loads(sent[0].content)
    assert sent[1] is history[1]
    assert "manual_history" not in json.loads(history[0].content)
