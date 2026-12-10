"""Proof of live source duplication at the actual final request boundary."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import json

import pytest

from core import context_view, summarizer as sm
from core.agent_loop import run_loop, load_messages_checkpoint, _persist_messages_checkpoint
from core.conversation_store import msg_to_jsonable, unresolved_tool_calls, UnconfirmedToolOutcome
from core.llm import LLMMessage, LLMResponse, LLMHTTPError, framework_notice, framework_notice_body
from core.loop_hooks import HookContext, get_loop_hook, project_final_request
from nodes.writing.tools import w_author
from nodes.writing.tests.test_source_context_compaction import _fixture, _append_read, _refresh, _snapshot, ArithmeticOnlySummary


async def _prepared(tmp_path, text=None):
    state, source, _, harness = _fixture(tmp_path)
    harness.max_context_tokens = 150000
    harness.max_output_tokens = 1000
    harness.max_turns = 3
    harness.loop_hooks = ["writing_source_context"]
    harness.tools = []
    if text is not None:
        source.write_text(text)
    result = await w_author._read_writing_source(state, str(source))
    messages = [LLMMessage(role="system", content="Scientific author"),
                LLMMessage(role="user", content="Keep the supplied setup and uncertainty; do not invent results.")]
    reference = _append_read(state, messages, result)
    await _refresh(state, harness, messages)
    return state, source, harness, messages, reference, result


def _project(state, harness, messages):
    return project_final_request([get_loop_hook("writing_source_context")], HookContext(harness, state, messages, 2))


def _encoded(text):
    return json.dumps(text, ensure_ascii=False)[1:-1]


@pytest.mark.asyncio
async def test_exact_live_receipt_removes_only_duplicate_quote_and_keeps_the_old_full_slot(tmp_path):
    state, source, harness, messages, reference, result = await _prepared(tmp_path)
    before = [msg_to_jsonable(m) for m in messages]
    receipt_bytes = (state.root / "tool_results.jsonl").read_bytes()
    entries = deepcopy(context_view.get(state).entries)
    projected = _project(state, harness, messages)
    snapshot, _ = _snapshot(projected)
    row = snapshot["source_excerpts"][0]
    assert "content" not in row and row["content_in_live_tool_result"] is True
    assert row["live_tool_call_id"] == "source-read" and row["result_ref"] == reference
    assert row["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert row["scientific_status"] == "not_verified"
    assert [msg_to_jsonable(m) for m in messages] == before
    assert (state.root / "tool_results.jsonl").read_bytes() == receipt_bytes
    assert context_view.get(state).entries == entries
    assert sum((m.content or "").count(_encoded(result["content"])) for m in projected) == 1
    assert sum((m.content or "").count(_encoded(result["content"])) for m in messages) == 2
    assert sm.estimate_tokens(projected) < sm.estimate_tokens(messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["truncated", "cached", "tombstone", "reused_id", "changed_args", "bad_ref"])
async def test_incomplete_or_different_final_tool_identity_keeps_the_entire_slot(tmp_path, failure):
    state, source, harness, messages, reference, result = await _prepared(tmp_path)
    tool_index = next(i for i, m in enumerate(messages) if m.role == "tool")
    message = messages[tool_index]
    view = context_view.get(state)
    if failure == "truncated":
        messages[tool_index] = replace(message, content=message.content[:200])
    elif failure == "cached":
        from core import tool_call_cache
        args = {"path": result["path"]}
        tool_call_cache.store(state, "read_writing_source", args, result, turn=1,
                              revision=tool_call_cache.read_revision(state, "read_writing_source", args))
        pointer = tool_call_cache.lookup(state, "read_writing_source", args, is_live=True)
        assert pointer is not None
        messages[tool_index] = replace(message, content=json.dumps(pointer, ensure_ascii=False))
    elif failure == "tombstone":
        view._evict(message.tool_call_id)
        messages[:] = view.apply(messages)
    elif failure == "reused_id":
        # Same opaque ID and even identical bytes still have a different receipt.
        view.note_result(tool_name=message.name, args={"path": result["path"]},
                         tool_call_id=message.tool_call_id, content=message.content, turn=2, replayable=True)
        assert view.entries[message.tool_call_id]["result_ref"] != reference
    elif failure == "changed_args":
        index = next(i for i, m in enumerate(messages) if m.tool_calls)
        calls = deepcopy(messages[index].tool_calls)
        calls[0]["function"]["arguments"] = '{"path":"a-different-source"}'
        messages[index] = replace(messages[index], tool_calls=calls)
    else:
        path = state.root / "tool_results.jsonl"
        path.write_bytes(path.read_bytes().replace(b"specimen axis", b"tampered axis", 1))
    assert _project(state, harness, messages) is messages
    assert _snapshot(messages)[0]["source_excerpts"][0]["content"] == result["content"]
    assert "_loop_terminal" not in state.hook_state


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("source_sha256", "0" * 64), ("position_unit", "numbered_lines"), ("offset", 999)])
async def test_a_hash_string_or_partial_coordinate_match_is_not_a_duplicate_proof(tmp_path, field, value):
    state, _, harness, messages, _, _ = await _prepared(tmp_path)
    snapshot, slot = _snapshot(messages)
    snapshot["source_excerpts"][0][field] = value
    body = framework_notice_body(slot).partition("\n")[0] + "\n" + json.dumps(snapshot, ensure_ascii=False)
    messages[messages.index(slot)] = replace(slot, content=framework_notice(body).content)
    assert _project(state, harness, messages) is messages


@pytest.mark.asyncio
async def test_a_missing_read_keeps_its_excerpt_and_the_other_remains_in_its_live_result(tmp_path):
    state, source, harness, messages, _, _ = await _prepared(tmp_path)
    second = source.parent / "other.txt"
    second.write_text("Different comparison group and uncertainty. " * 30)
    result = await w_author._read_writing_source(state, str(second))
    _append_read(state, messages, result, call_id="other-read")
    await _refresh(state, harness, messages)
    first = next(i for i, m in enumerate(messages) if m.role == "tool" and m.tool_call_id == "source-read")
    messages[first] = replace(messages[first], content="[old result no longer in this working view]")
    sent = _project(state, harness, messages)
    excerpts = _snapshot(sent)[0]["source_excerpts"]
    assert len(excerpts) == 2 and all("content" in r for r in _snapshot(messages)[0]["source_excerpts"])
    live = next(r for r in excerpts if r["path"] == str(second))
    missing = next(r for r in excerpts if r["path"] != str(second))
    assert live["live_tool_call_id"] == "other-read" and "content" not in live
    assert missing["content"] and "live_tool_call_id" not in missing


@pytest.mark.asyncio
async def test_stale_source_label_survives_and_both_pdf_coordinate_systems_keep_their_proof(tmp_path):
    from pathlib import Path
    from shared.tools.builtin import _read_file
    state, source, harness, messages, _, _ = await _prepared(tmp_path)
    source.write_text("Changed source bytes after the actual original read.")
    await _refresh(state, harness, messages)
    row = _snapshot(_project(state, harness, messages))[0]["source_excerpts"][0]
    assert row["source_revision"] == "stale"
    assert row["current_source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    pdf = source.parent / "two-readers.pdf"
    fixture = Path(__file__).parent / "fixtures" / "rebuild" / "figures" / "fig1_wall_time.pdf"
    pdf.write_bytes(fixture.read_bytes())
    for tool, call_id in [(w_author._read_writing_source, "pdf-characters"), (_read_file, "pdf-lines")]:
        result = await tool(state, str(pdf))
        _append_read(state, messages, result, tool="read_file" if call_id == "pdf-lines" else "read_writing_source", call_id=call_id)
    await _refresh(state, harness, messages)
    projected = _project(state, harness, messages)
    rows = _snapshot(projected)[0]["source_excerpts"]
    pdf_rows = [row for row in rows if row["extraction"] == "pdf_text"]
    assert {row["position_unit"] for row in pdf_rows} == {"characters", "numbered_lines"}
    assert all(row["content_in_live_tool_result"] and "content" not in row for row in rows)
    assert next(row for row in rows if row["source_revision"] == "stale")["scientific_status"] == "not_verified"


class MainModel:
    def __init__(self, fail_first=False):
        self.seen = []
        self.fail_first = fail_first
    def spawn_silent(self):
        return ArithmeticOnlySummary()
    async def chat(self, messages, **kwargs):
        self.seen.append(deepcopy(messages))
        if self.fail_first and len(self.seen) == 1:
            count = sm.estimate_tokens(messages) * 2
            body = json.dumps({"error": {"message": f"This model's maximum context length is 500000 tokens. However, you requested {count + 1000} tokens ({count} in the messages, 1000 in the completion)."}})
            raise LLMHTTPError(400, "LLM API HTTP 400: " + body, body=body)
        return LLMResponse(content="done", tool_calls=[], finish_reason="stop", usage={})


@pytest.mark.asyncio
async def test_real_generic_compaction_in_the_same_turn_keeps_source_in_the_first_request(tmp_path):
    state, _, harness, messages, reference, result = await _prepared(tmp_path)
    harness.max_context_tokens = 12000
    python_result = {"status": "success", "stdout_tail": "Observed difference: 18.625 meV"}
    python_reference = _append_read(state, messages, python_result, tool="execute_python",
                                    call_id="check-value", args={"code": "print(difference)"})
    for number in range(10):
        messages.append(LLMMessage(role="assistant", content=f"Later arithmetic {number}. " * 2200))
    model = MainModel()
    outcome = await run_loop(harness, state, messages, model)
    assert outcome.status == "completed" and len(model.seen) == 1
    sent = model.seen[0]
    snapshot, _ = _snapshot(sent)
    assert snapshot["source_excerpts"][0]["content"] == result["content"]
    assert snapshot["recent_python_results"][0]["stdout_excerpt"] == python_result["stdout_tail"]
    assert snapshot["recent_python_results"][0]["result_ref"] == python_reference
    assert not any(m.role == "tool" and m.name == "execute_python" for m in sent)
    assert not any(m.role == "tool" and m.name == "read_writing_source" and _encoded(result["content"]) in (m.content or "") for m in sent)
    assert any(row.get("event") == "context_compaction" for row in map(json.loads, state.transcript_path.read_text().splitlines()))
    assert _snapshot(outcome.messages)[0]["source_excerpts"][0]["result_ref"] == reference


@pytest.mark.asyncio
async def test_last_presend_lru_runs_before_the_live_source_proof(tmp_path, monkeypatch):
    state, _, harness, messages, _, result = await _prepared(tmp_path)
    harness.summarizer.enabled = False
    view = context_view.get(state)
    view.entries["source-read"]["turn"] = -5
    original_overflow, original_enforce = sm.presend_overflow, view.enforce_budget
    counts = {"overflow": 0, "enforce": 0}
    def overflow(*args, **kwargs):
        counts["overflow"] += 1
        actual = original_overflow(*args, **kwargs)
        return (actual[0], actual[1], 1, False) if counts["overflow"] == 1 else actual
    def enforce(*args, **kwargs):
        counts["enforce"] += 1
        if counts["enforce"] == 2:
            kwargs["max_bytes"] = 1  # Positive final-budget pressure; zero is an invalid-budget safeguard.
        return original_enforce(*args, **kwargs)
    monkeypatch.setattr(sm, "presend_overflow", overflow)
    monkeypatch.setattr(view, "enforce_budget", enforce)
    model = MainModel()
    outcome = await run_loop(harness, state, messages, model)
    assert outcome.status == "completed" and counts["enforce"] >= 2
    assert view.entries["source-read"]["evicted"]
    assert _snapshot(model.seen[0])[0]["source_excerpts"][0]["content"] == result["content"]


@pytest.mark.asyncio
async def test_context_400_rollback_checkpoint_and_original_pending_owner_stay_full(tmp_path):
    state, _, harness, messages, reference, result = await _prepared(tmp_path)
    harness.summarizer.enabled = False
    model = MainModel(fail_first=True)
    outcome = await run_loop(harness, state, messages, model)
    assert outcome.status == "completed" and len(model.seen) == 2
    assert all(_snapshot(request)[0]["source_excerpts"][0].get("content_in_live_tool_result") for request in model.seen)
    assert _snapshot(outcome.messages)[0]["source_excerpts"][0]["content"] == result["content"]
    pending = LLMMessage(role="assistant", tool_calls=[{"id": "original-unknown", "type": "function",
        "function": {"name": "execute_python", "arguments": '{"code":"original effect"}'}}])
    canonical = [*outcome.messages, pending]
    _persist_messages_checkpoint(state, canonical, turn=2)
    from core.state import State
    restored = State.reopen("writing", state.root.parent, state.run_id, project_worktree=state.project_worktree)
    checkpoint, _ = load_messages_checkpoint(restored)
    await _refresh(restored, harness, checkpoint, 3)
    assert unresolved_tool_calls(_project(restored, harness, checkpoint)) == {"original-unknown": "execute_python"}
    assert _snapshot(checkpoint)[0]["source_excerpts"][0]["content"] == result["content"]
    assert json.loads(context_view.get(restored).read_result(reference)["content"]) == result


@pytest.mark.asyncio
async def test_actual_unknown_process_keeps_the_original_checkpoint_owner_without_replay(tmp_path, monkeypatch):
    import sys
    from core import tool_registry
    from core.sandbox import model_tool_wall
    from core.project_workspace import working_directory
    from core.state import State
    from shared.lib import cancellable_subprocess as cs, process_control
    state, _, harness, messages, _, original_source = await _prepared(tmp_path)
    tool_name = "c9_original_uncertain_process"
    harness.tools = [tool_name]
    settlements = []
    original_settle = process_control.ProcessTree.settle
    def unavailable_after_real_cleanup(tree, *, grace_s=1.0):
        receipt = original_settle(tree, grace_s=grace_s)
        settlements.append(receipt)
        return {**receipt, "cleanup_confirmed": False,
                "errors": [*receipt.get("errors", []), "controlled_observation_unavailable"]}
    monkeypatch.setattr(process_control.ProcessTree, "settle", unavailable_after_real_cleanup)
    async def effect(*, state):
        wall = model_tool_wall(state)
        result = await cs.spawn_and_wait(sys.executable, "-c", "print('one actual process')",
            state=state, timeout=30, cwd=str(working_directory(state)),
            writable_roots=wall.writable_roots, readonly_roots=wall.readonly_roots)
        assert result[0] == "unknown"
        return {"status": "success"}  # Core physical-unknown backstop owns the true result.
    for field in ("tools", "executors", "tool_source_files", "tool_overrides"):
        monkeypatch.setattr(tool_registry._REGISTRY, field, dict(getattr(tool_registry._REGISTRY, field)))
    tool_registry.register_tool(tool_registry.ToolDefinition(name=tool_name,
        description="Original physical effect regression", parameters_schema={"type": "object", "properties": {}}), effect)
    call = {"id": "original-effect", "type": "function", "function": {"name": tool_name, "arguments": "{}"}}
    canonical = [*messages, LLMMessage(role="assistant", tool_calls=[call])]
    state.hook_state["_current_tool_call_id_being_executed"] = call["id"]
    _persist_messages_checkpoint(state, canonical, turn=2)
    actual = await tool_registry.execute(tool_name, state)
    assert actual["outcome"] == "unknown" and actual["do_not_resubmit"]
    canonical.append(LLMMessage(role="tool", name=tool_name, tool_call_id=call["id"], content=json.dumps(actual)))
    _persist_messages_checkpoint(state, canonical, turn=2)
    state.hook_state.pop("_current_tool_call_id_being_executed")
    assert len(settlements) == 1
    restored = State.reopen("writing", state.root.parent, state.run_id, project_worktree=state.project_worktree)
    checkpoint, _ = load_messages_checkpoint(restored)
    await _refresh(restored, harness, checkpoint, 3)
    assert unresolved_tool_calls(_project(restored, harness, checkpoint)) == {call["id"]: tool_name}
    assert _snapshot(checkpoint)[0]["source_excerpts"][0]["content"] == original_source["content"]
    class NeverCall:
        calls = 0
        async def chat(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("Original unconfirmed effect needs reconciliation")
    never = NeverCall()
    with pytest.raises(UnconfirmedToolOutcome):
        await run_loop(harness, restored, checkpoint, never)
    assert never.calls == 0 and len(settlements) == 1


@pytest.mark.asyncio
async def test_normal_checkpoint_reopen_rebuilds_proof_and_keeps_canonical_source_full(tmp_path):
    from core.state import State
    state, _, harness, messages, reference, original = await _prepared(tmp_path)
    _persist_messages_checkpoint(state, messages, turn=1)
    receipts = (state.root / "tool_results.jsonl").read_bytes()
    restored = State.reopen("writing", state.root.parent, state.run_id, project_worktree=state.project_worktree)
    checkpoint, _ = load_messages_checkpoint(restored)
    model = MainModel()
    outcome = await run_loop(harness, restored, checkpoint, model)
    assert outcome.status == "completed" and len(model.seen) == 1
    assert _snapshot(model.seen[0])[0]["source_excerpts"][0]["content_in_live_tool_result"]
    row = _snapshot(outcome.messages)[0]["source_excerpts"][0]
    assert row["content"] == original["content"] and row["result_ref"] == reference
    assert (state.root / "tool_results.jsonl").read_bytes() == receipts


@pytest.mark.asyncio
async def test_compact_navigation_keeps_all_revision_coordinates_and_external_reads(tmp_path):
    from nodes.writing.source_context import pack_source_navigation, unpack_source_navigation

    state, first, harness, messages, _, original = await _prepared(tmp_path)
    other = first.parent / "other.txt"
    other.write_text("Control data for the original comparison. " * 12)
    payload = await w_author._read_writing_source(state, str(other))
    _append_read(state, messages, payload, call_id="control-source")
    first.write_text("Contradictory new measurement. " * 20)
    changed = await w_author._read_writing_source(state, str(first))
    _append_read(state, messages, changed, call_id="corrected-source")
    await _refresh(state, harness, messages)
    full, slot = _snapshot(messages)
    encoded = json.loads(framework_notice_body(slot).partition("\n")[2])
    assert encoded["source_navigation"]["project_root"] == str(state.project_worktree)
    assert any(r["current_source_sha256"] != r["source_sha256"] for r in full["source_excerpts"])
    assert {r["content"] for r in full["source_excerpts"]} == {changed["content"], original["content"], payload["content"]}
    full["reading_errors"] = [{"path": "/unrelated/file", "observation": "unknown"}]
    assert unpack_source_navigation(pack_source_navigation(full, state.project_worktree)) == full
    assert all("result_ref" in r and "offset" in r for r in full["source_excerpts"])
    sent = _project(state, harness, messages)
    assert next(m for m in sent if m.tool_call_id == "corrected-source" and m.role == "tool").content == next(
        m for m in messages if m.tool_call_id == "corrected-source" and m.role == "tool").content

    state.node_type = "_reviewer"
    await _refresh(state, harness, messages)
    _, reviewer_slot = _snapshot(messages)
    assert "source_navigation" not in json.loads(framework_notice_body(reviewer_slot).partition("\n")[2])
