"""Actual saved draft/provider-batch work boundaries, not a scientific benchmark."""

from core import cancellation as _test_cancellation
import json

import pytest

from core.llm import LLMResponse
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, WorkScript


class SubmittedDraft(WorkScript):
    async def chat(self, messages, **kwargs):
        from core.cancellation import current_state
        state = current_state()
        if state.node_type == "writing" and not self.author_calls:
            self.author_calls.append((state.run_id, state.hook_state["_current_turn"]))
            return LLMResponse(content="", tool_calls=[
                {"id": "actual-draft-export", "type": "function", "function": {"name": "submit_manuscript", "arguments": '{"source_only":true}'}},
                {"id": "actual-batch-source-read", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": str(self.evidence)})}},
            ], finish_reason="tool_calls", usage={})
        if state.node_type == "writing":
            joined = "\n".join(message.content or "" for message in messages)
            assert "Actual native scientific opinion" in joined, "Successful draft export must yield before further author orchestration"
            tools = {message.tool_call_id: message for message in messages if message.role == "tool"}
            assert {"actual-draft-export", "actual-batch-source-read"} <= tools.keys()
            receipt = json.loads(tools["actual-draft-export"].content)
            assert receipt["status"] == "success" and state.read_artifact(receipt["artifact"]["id"])
        return await super().chat(messages, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_yield_return", [False, True])
async def test_successful_submit_yields_after_real_batch_ack_and_recovers_before_adapter_transition(tmp_path, monkeypatch, lose_yield_return):
    from shared.tools.run_node import _run_node_tool
    import core.agent_loop as core_loop
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    script = SubmittedDraft(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    real_persist = core_loop._persist_messages_checkpoint
    lost = False

    def persist(state, messages, *, turn):
        nonlocal lost
        real_persist(state, messages, turn=turn)
        result = (state.hook_state.get("_core_segment_receipt") or {}).get("result") or {}
        if lose_yield_return and not lost and result.get("terminal_cause") == "node_work_yield":
            lost = True
            raise OSError("Actual yielded candidate committed before adapter stage")

    monkeypatch.setattr(core_loop, "_persist_messages_checkpoint", persist)
    if lose_yield_return:
        with pytest.raises(OSError, match="before adapter stage"):
            await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        author_id = script.author_calls[0][0]
        author_root = parent.root.parent / author_id
        actual = json.loads((author_root / "messages_checkpoint.json").read_text())
        assert actual["hook_state"]["_core_segment_receipt"]["result"]["terminal_cause"] == "node_work_yield"
        assert any(message.get("tool_call_id") == "actual-draft-export" for message in actual["messages"])
        assert not (author_root / "runtime_phases.json").exists()
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs, resume_run_id=author_id)
    else:
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        author_id = result["child_run_id"]
    assert result["status"] == "success", result
    assert {run for run, turn in script.author_calls} == {author_id}
    assert [turn for run, turn in script.author_calls] == [1, 2, 3]
    assert len(set(script.reviewer_calls)) == 1
    work = json.loads((parent.root.parent / author_id / "writing_execution.json").read_text())
    assert work["draft_candidate"]["terminal_cause"] == "node_work_yield"
    assert work["draft_candidate"]["status"] == "suspended"
    assert work["stage"] == "done" and work["delivery"]["source_bundle_path"]
    events = [json.loads(line) for line in (parent.root.parent / author_id / "transcript.jsonl").read_text().splitlines()]
    before_science = events[:next(index for index, event in enumerate(events) if event.get("event") == "runtime_phase_prepared")]
    assert any(event.get("event") == "node_work_yield" for event in before_science)
    assert not any(event.get("event") in {"loop_finished", "loop_pause"} for event in before_science)


@pytest.mark.asyncio
async def test_submit_batch_pause_yields_only_after_the_actual_question_was_answered(tmp_path, monkeypatch):
    from shared.tools.run_node import _run_node_tool
    from core.pause import clear_all
    from core.pause_driver import drive_pause_chain
    from core.executor import finalize_run
    parent, inputs, evidence = parent_and_inputs(tmp_path)

    class WithQuestion(SubmittedDraft):
        async def chat(self, messages, **kwargs):
            result = await super().chat(messages, **kwargs)
            if result.tool_calls and result.tool_calls[0]["id"] == "actual-draft-export":
                result.tool_calls.append({"id": "actual-batch-question", "type": "function", "function": {
                    "name": "request_human_input", "arguments": '{"question":"Confirm the actual source access"}'}})
            return result

    script = WithQuestion(evidence)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    clear_all()
    try:
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        assert result["status"] == "pause" and script.reviewer_calls == []
        author_id = result["child_run_id"]
        async def answer(event):
            return "Continue with the actual sources"
        await drive_pause_chain(ask_fn=answer, finalize_fn=finalize_run)
        assert [turn for run, turn in script.author_calls] == [1, 2, 3]
        assert len(set(script.reviewer_calls)) == 1
        work = json.loads((parent.root.parent / author_id / "writing_execution.json").read_text())
        assert work["draft_candidate"]["terminal_cause"] == "node_work_yield"
    finally:
        clear_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("other_result", ["failed_submit", "stop", "unknown"])
async def test_failed_or_unsettled_batch_does_not_use_successful_submit_as_an_escape(tmp_path, monkeypatch, other_result):
    from shared.tools.run_node import _run_node_tool
    from core import tool_registry, cancellation
    from core.conversation_store import UnconfirmedToolOutcome
    from core.llm import LLMResponse
    from nodes.writing.tools.w_deliver import _submit_manuscript
    parent, inputs, evidence = parent_and_inputs(tmp_path)
    calls = []

    class Boundary:
        async def chat(self, messages, **kwargs):
            from core.cancellation import current_state
            state = current_state()
            calls.append(state.node_type)
            if len(calls) == 1:
                return LLMResponse(content="", tool_calls=[{"id": "real-submit-boundary", "type": "function",
                    "function": {"name": "submit_manuscript", "arguments": '{"source_only":true}'}}], finish_reason="tool_calls", usage={})
            if other_result == "failed_submit":
                # A genuine error remains in this ordinary author context;
                # Stop ends the fixture without letting it naturally finish.
                cancellation.execution_for(state).interrupt({"reason": "End failed-submit fixture"})
                cancellation.check("fixture_after_failed_submit")
            if other_result == "unknown":
                # Core may allow an observation/status turn for an unknown
                # operation, but it must not yield into a new reviewer phase.
                assert state.node_type == "writing" and not (state.root / "runtime_phases.json").exists()
                raise UnconfirmedToolOutcome("Actual source operation is still unconfirmed")
            pytest.fail("Stop or unknown should prevent another author/reviewer model request")

    async def submit(state, **kwargs):
        if other_result == "failed_submit":
            return {"status": "error", "error": "Actual submit operation did not save a source"}
        result = await _submit_manuscript(state, **kwargs)
        assert result["status"] == "success"
        if other_result == "stop":
            cancellation.execution_for(state).interrupt({"reason": "Actual Stop after source save"})
            _test_cancellation.execution_for(state).interrupt({"reason":"test stop", "requested_by":"test"})
            return result
        return {**result, "status": "unknown", "do_not_resubmit": True, "outcome": "unknown"}

    monkeypatch.setitem(tool_registry._REGISTRY.executors, "submit_manuscript", submit)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: Boundary())
    if other_result == "unknown":
        with pytest.raises(UnconfirmedToolOutcome):
            await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
    else:
        result = await _run_node_tool(parent, node_type="writing", node_inputs=inputs)
        assert result["child_status"] == "cancelled"
    assert "_reviewer" not in calls
