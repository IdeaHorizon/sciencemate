"""A real native Core breaker cannot be reset by the Writing work runner."""
import json

import pytest

from core.llm import LLMResponse
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, WorkScript


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_in_revision", [False, True])
async def test_real_repeated_boundary_error_stops_owner_without_new_science_or_layout_loop(tmp_path, monkeypatch, fail_in_revision):
    from core.cancellation import current_state
    from shared.tools.run_node import _run_node_tool
    parent, inputs, evidence = parent_and_inputs(tmp_path)

    class RepeatedFailure(WorkScript):
        failed_requests = 0
        failed_author = None

        async def chat(self, messages, **kwargs):
            state = current_state()
            should_fail = state.node_type == "writing" and (not fail_in_revision or self.review_steps == 2)
            if should_fail:
                self.failed_author = state.run_id
                self.failed_requests += 1
                assert self.failed_requests <= 16, "Ordinary Core must terminate repeated failed work"
                assert "write_file" in {(row.get("function") or {}).get("name") for row in kwargs.get("tools") or []}
                return LLMResponse(content="", tool_calls=[{"id": f"actual-repeated-write-{self.failed_requests}", "type": "function", "function": {
                    "name": "write_file", "arguments": '{"path":"/outside-this-project/blocked-source.tex","content":"must not be written"}'}}],
                    finish_reason="tool_calls", usage={})
            if state.node_type == "_reviewer" and not fail_in_revision:
                pytest.fail("A draft's real breaker must not be bypassed by a new scientific phase")
            return await super().chat(messages, **kwargs)

    script = RepeatedFailure(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    root = parent.root.parent / result["child_run_id"]
    work = json.loads((root / "writing_execution.json").read_text())
    assert work["stage"] == "stopped" and work["candidate"]["terminal_kind"] == "failure"
    assert work["stopped_cause"] in {"progress_circuit_break", "protocol_circuit_break", "degenerate_repetition"}
    assert script.failed_requests >= 5
    assert work["delivery"]["delivery_format"] == "source_only"
    assert not (root / "runtime_visual_phases").exists()
    assert len(set(script.reviewer_calls)) == (1 if fail_in_revision else 0)
    events = [json.loads(line) for line in (root / "transcript.jsonl").read_text().splitlines()]
    stop = next(index for index, event in enumerate(events) if event.get("event") == "writing_work_stopped")
    assert not any(event.get("event") in {"llm_request", "runtime_phase_prepared", "runtime_visual_phase_prepared"} for event in events[stop + 1:])
    count = script.failed_requests
    assert result["stopped_author"]["same_run_resumable"] is False
    assert result["stopped_author"]["cause"] == work["stopped_cause"]
    parent_log = parent.root / "transcript.jsonl"
    def dispatch_count():
        return sum(json.loads(line).get("event") == "node_dispatched" for line in parent_log.read_text().splitlines())
    before_count = dispatch_count()
    before_child = (root / "transcript.jsonl").read_bytes()
    # Reading/reconciling the same stopped execution does not silently restart
    # its author or its native failure counter.
    again = await _run_node_tool(parent, node_type="writing", resume_run_id=result["child_run_id"], node_inputs=inputs)
    assert again["child_status"] == "failed" and script.failed_requests == count
    assert again["new_child_dispatched"] is False and again["stopped_author"] == result["stopped_author"]
    assert dispatch_count() == before_count and (root / "transcript.jsonl").read_bytes() == before_child
    from shared.tools.run_node import _compact_run_node_result
    assert '"same_run_resumable": false' in _compact_run_node_result(json.dumps(again))
    from nodes.writing.work_owner import stopped_author_result
    from dataclasses import replace
    assert stopped_author_result(replace(parent, run_id="other-parent"), result["child_run_id"]) is None


@pytest.mark.asyncio
async def test_recorded_native_failure_before_segment_receipt_cannot_become_historical_submit_yield(tmp_path, monkeypatch):
    from dataclasses import replace
    from core.loop_hooks import LoopHook
    from core import loop_hooks
    import core.loader as loader
    import core.executor as executor
    import core.agent_loop as core_loop
    from shared.tools.run_node import _run_node_tool
    from nodes.writing.tests.test_submit_work_yield import SubmittedDraft
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    script = SubmittedDraft(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)

    async def native_stop(ctx):
        if any(row["name"] == "submit_manuscript" and row["result"].get("status") == "success" for row in ctx.tool_call_records):
            ctx.state.hook_state["_loop_terminal"] = {"status": "failed", "reason": "Actual native terminal before runtime yield"}

    hook = "fixture_actual_native_terminal"
    monkeypatch.setitem(loop_hooks._HOOKS, hook, LoopHook(name=hook, on_turn_end=native_stop))
    original = loader.load_harness
    load = lambda name: replace(original(name), loop_hooks=[*original(name).loop_hooks, hook]) if name == "writing" else original(name)
    monkeypatch.setattr(loader, "load_harness", load)
    monkeypatch.setattr(executor, "load_harness", load)
    persist = core_loop._persist_messages_checkpoint
    lost = False

    def fail_before_receipt(state, messages, *, turn):
        nonlocal lost
        actual = (state.hook_state.get("_core_segment_receipt") or {}).get("result") or {}
        if not lost and actual.get("terminal_kind") == "failure":
            lost = True
            raise OSError("Native failure recorded before segment receipt")
        return persist(state, messages, turn=turn)

    monkeypatch.setattr(core_loop, "_persist_messages_checkpoint", fail_before_receipt)
    with pytest.raises(OSError, match="before segment receipt"):
        await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    author_id = script.author_calls[0][0]
    path = parent.root.parent / author_id
    checkpoint = json.loads((path / "messages_checkpoint.json").read_text())
    assert "_core_segment_receipt" not in checkpoint["hook_state"]
    events = [json.loads(line) for line in (path / "transcript.jsonl").read_text().splitlines()]
    assert any(row.get("event") == "loop_terminal_requested_by_hook" and row.get("status") == "failed" for row in events)
    await _run_node_tool(parent, node_type="writing", node_inputs=inputs, resume_run_id=author_id)
    work = json.loads((path / "writing_execution.json").read_text())
    assert work["stage"] == "stopped" and work["stopped_cause"] == "hook_terminal_failed"
    assert len(script.author_calls) == 1 and not script.reviewer_calls


def test_old_unresolved_provider_exchange_prevents_recovery_yield(tmp_path):
    from core.agent_loop import _acknowledged_work_yield
    from core.llm import LLMMessage
    parent, _, _ = parent_and_inputs(tmp_path)
    messages = [
        LLMMessage(role="assistant", content="", tool_calls=[{"id": "older-unsettled-exchange", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}]),
        LLMMessage(role="assistant", content="", tool_calls=[{"id": "later-recorded-submit", "type": "function", "function": {"name": "submit_manuscript", "arguments": "{}"}}]),
        LLMMessage(role="tool", name="submit_manuscript", tool_call_id="later-recorded-submit", content='{"status":"success"}'),
    ]
    assert _acknowledged_work_yield(parent, messages, ("submit_manuscript",), start_turn=1) is None
