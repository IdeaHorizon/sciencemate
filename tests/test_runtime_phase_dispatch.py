"""Actual Core child lifecycle with a scripted provider, never quality evidence."""

from core import cancellation as _test_cancellation
import asyncio
import json

import pytest

from core import runtime_phase
from core.llm import LLMResponse
from nodes.writing.tests.test_project_native_review import _bound_author


def prepared_author(tmp_path):
    state = _bound_author(tmp_path)
    subject = state.save_artifact("manuscript", "phase_source_snapshot", "ACTUAL_FROZEN_PHASE_SOURCE", metadata={
        "review_subject_mode": "source_only", "snapshot_for_run_id": state.run_id,
        "manuscript_scope": {"project_id": state.project_id, "session_id": state.session_id, "manuscript_path": "paper/manuscript"},
        "review_request": {"kind": "focused"}})
    actual = state.read_artifact(subject["id"])
    identity = {"artifact_id": subject["id"], "version": actual["version"], "content_hash": actual["content_hash"]}
    arguments = {"phase_key": "initial_scientific_read", "request_identity": "actual-accepted-task-digest",
        "subject_identity": identity, "node_type": "_reviewer",
        "node_inputs": {"artifact_id": subject["id"], "source_node_type": "writing", "producer_run_id": state.run_id},
        "forward_artifact_ids": [subject["id"]]}
    return state, arguments


class NativePhaseReviewer:
    model = "scripted-runtime-lifecycle"

    def __init__(self, parent):
        self.parent, self.turns = parent, 0

    async def chat(self, messages, **kwargs):
        self.turns += 1
        phase = runtime_phase.load(self.parent)["phases"]["initial_scientific_read"]
        record = phase["dispatch"]
        assert record["child_run_id"] and record["origin"] == "runtime_phase"
        assert "call_id" not in record
        from core.pause import find_child_state
        from core.side_effect_contract import promised_read_only
        child = find_child_state(record["child_run_id"])
        assert child is not None and child.parent_run_id == self.parent.run_id
        assert promised_read_only(child) is not None
        if self.turns == 1:
            name, arguments = "read_argument_context", {}
        elif self.turns == 2:
            last = next(message for message in reversed(messages) if message.role == "tool")
            read = json.loads(last.content)
            assert "ACTUAL_FROZEN_PHASE_SOURCE" in "".join(row["content"] for row in read["manuscript"])
            name, arguments = "submit_scientific_review", {"review": {"summary": "Actual runtime-phase source observation, not scientific certification."}}
        else:
            return LLMResponse(content="Native opinion saved.", tool_calls=[], finish_reason="stop", usage={})
        return LLMResponse(content="", tool_calls=[{"id": f"real-reviewer-provider-{self.turns}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}], finish_reason="tool_calls", usage={})


def events(state, kind):
    return [row for line in state.transcript_path.read_text().splitlines()
            if (row := json.loads(line)).get("event") == kind]


def test_actual_phase_dispatch_binds_before_first_model_and_twice_recovers_lost_result(tmp_path, monkeypatch):
    state, arguments = prepared_author(tmp_path)
    script = NativePhaseReviewer(state)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    normal_result = runtime_phase._phase_result
    first = True

    def lost_result(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            raise RuntimeError("Lost the outer result after real child save/finish")
        return normal_result(*args, **kwargs)

    monkeypatch.setattr(runtime_phase, "_phase_result", lost_result)
    with pytest.raises(RuntimeError, match="Lost the outer result"):
        asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    saved = runtime_phase.load(state)["phases"][arguments["phase_key"]]
    child_id = saved["dispatch"]["child_run_id"]
    assert saved["result"]["child_run_id"] == child_id
    turns = script.turns
    for _ in range(2):
        result = asyncio.run(runtime_phase.dispatch_child(state, **arguments))
        assert result["child_run_id"] == child_id and not result["runtime_phase"]["pending"]
        assert result["runtime_phase"]["origin"] == "runtime_phase"
    assert script.turns == turns == 2
    assert len(events(state, "subagent_call_start")) == len(events(state, "runtime_phase_child_bound")) == 1
    assert not events(state, "tool_call") and not (state.root / "messages_checkpoint.json").exists()


@pytest.mark.parametrize("corruption", ["json", "identity", "inputs"])
def test_changed_or_unreadable_phase_store_is_not_a_fresh_dispatch(tmp_path, monkeypatch, corruption):
    state, arguments = prepared_author(tmp_path)
    script = NativePhaseReviewer(state)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    path = state.root / "runtime_phases.json"
    saved = json.loads(path.read_text())
    if corruption == "json":
        path.write_text("{broken")
    elif corruption == "identity":
        saved["owner"]["run_id"] = "some-other-run"
        path.write_text(json.dumps(saved))
    else:
        saved["phases"][arguments["phase_key"]]["dispatch"]["execution"]["node_inputs"] = {"different": True}
        path.write_text(json.dumps(saved))
    with pytest.raises(ValueError):
        asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    assert script.turns == 2 and len(events(state, "subagent_call_start")) == 1


def test_conflicting_phase_subject_or_request_does_not_replace_child(tmp_path, monkeypatch):
    state, arguments = prepared_author(tmp_path)
    script = NativePhaseReviewer(state)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    with pytest.raises(ValueError, match="different work"):
        asyncio.run(runtime_phase.dispatch_child(state, **{**arguments, "request_identity": "different-human-task"}))
    assert script.turns == 2


def test_runtime_phase_does_not_borrow_an_outstanding_provider_exchange(tmp_path):
    from core.agent_loop import _persist_messages_checkpoint
    from core.llm import LLMMessage
    state, arguments = prepared_author(tmp_path)
    message = LLMMessage(role="assistant", content="", tool_calls=[{"id": "actual-pending-provider-call", "type": "function",
        "function": {"name": "read_file", "arguments": "{}"}}])
    _persist_messages_checkpoint(state, [message], turn=1)
    with pytest.raises(ValueError, match="provider exchange"):
        asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    assert not (state.root / "runtime_phases.json").exists()


def test_normal_callable_and_parent_stop_boundaries_apply_before_any_child(tmp_path):
    from core.cancellation import RunCancelled
    state, arguments = prepared_author(tmp_path)
    state.hook_state["_callable_nodes"] = []
    result = asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    assert result["status"] == "error" and not result["runtime_phase"]["child_run_id"]
    assert not events(state, "subagent_call_start")
    _test_cancellation.execution_for(state).interrupt({"reason": "Actual parent Stop"})
    with pytest.raises(RunCancelled):
        asyncio.run(runtime_phase.dispatch_child(state, **{**arguments, "phase_key": "after_stop"}))
    assert "after_stop" not in runtime_phase.load(state)["phases"]


@pytest.mark.asyncio
async def test_real_paused_child_keeps_phase_and_resumes_without_a_fake_parent_exchange(tmp_path, monkeypatch):
    from core.pause import get_paused_run, clear_all
    from core.agent_loop import resume_loop
    from core.executor import finalize_run

    state, arguments = prepared_author(tmp_path)

    class Pausing(NativePhaseReviewer):
        asked = False

        async def chat(self, messages, **kwargs):
            if not self.asked:
                self.asked = True
                return LLMResponse(content="", tool_calls=[{"id": "actual-child-human-question", "type": "function", "function": {
                    "name": "request_human_input", "arguments": json.dumps({"question": "Actual source access question"})}}],
                    finish_reason="tool_calls", usage={})
            return await super().chat(messages, **kwargs)

    clear_all()
    try:
        script = Pausing(state)
        monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
        first = await runtime_phase.dispatch_child(state, **arguments)
        assert first["status"] == "pause" and first["runtime_phase"]["pending"]
        child_id = first["child_run_id"]
        child = get_paused_run(child_id)
        assert child is not None and child.parent_tool_call_id is None
        for _ in range(2):
            waiting = await runtime_phase.dispatch_child(state, **arguments)
            assert waiting["status"] == "pause" and waiting["child_run_id"] == child_id
        assert script.turns == 0 and len(events(state, "subagent_call_start")) == 1
        result = await resume_loop(child, "Continue with original source evidence")
        assert result.status == "completed"
        await finalize_run(child.state, child.harness, result, child.llm,
            depth=child.state.depth, sub_run_id=child.state.sub_run_id)
        collected = await runtime_phase.dispatch_child(state, **arguments)
        assert collected["child_run_id"] == child_id and not collected["runtime_phase"]["pending"]
        assert script.turns == 2 and len(events(state, "subagent_call_start")) == 1
    finally:
        clear_all()


def test_unknown_child_result_stays_pending_and_is_not_redispatched(tmp_path, monkeypatch):
    from core.conversation_store import UnconfirmedToolOutcome
    state, arguments = prepared_author(tmp_path)

    class Unknown:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            raise UnconfirmedToolOutcome("Actual child execution boundary has an unconfirmed outcome")

    script = Unknown()
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    first = asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    assert first["status"] == "unknown" and first["runtime_phase"]["pending"]
    assert first["child_run_id"]
    for _ in range(2):
        again = asyncio.run(runtime_phase.dispatch_child(state, **arguments))
        assert again["child_run_id"] == first["child_run_id"] and again["do_not_resubmit"]
    assert script.calls == 1 and len(events(state, "subagent_call_start")) == 1


def test_bind_write_failure_happens_before_any_child_model_or_tool_work(tmp_path, monkeypatch):
    state, arguments = prepared_author(tmp_path)
    script = NativePhaseReviewer(state)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    real_bind = runtime_phase.bind_dispatch
    first = True

    def fail_binding(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            raise OSError("Phase bind could not be persisted")
        return real_bind(*args, **kwargs)

    monkeypatch.setattr(runtime_phase, "bind_dispatch", fail_binding)
    with pytest.raises(OSError, match="could not be persisted"):
        asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    assert script.turns == 0
    prepared = runtime_phase.load(state)["phases"][arguments["phase_key"]]["dispatch"]
    assert "child_run_id" not in prepared
    result = asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    assert result["child_run_id"] and script.turns == 2
    assert len(events(state, "subagent_call_start")) == 1


@pytest.mark.asyncio
async def test_parent_stop_during_actual_child_request_settles_same_child_without_retry(tmp_path, monkeypatch):
    from core.cancellation import RunCancelled
    state, arguments = prepared_author(tmp_path)
    entered = asyncio.Event()
    abandoned = asyncio.Event()

    class Waiting:
        async def chat(self, messages, **kwargs):
            from core import cancellation
            entered.set()
            try:
                # The real LLM transport checks this same bound run signal
                # while a request is in flight. Keep that behavior in the stub.
                while not cancellation.current_signal():
                    await asyncio.sleep(0.02)
                cancellation.check("scripted-provider-in-flight")
            finally:
                abandoned.set()

    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: Waiting())
    work = asyncio.create_task(runtime_phase.dispatch_child(state, **arguments))
    await asyncio.wait_for(entered.wait(), timeout=5)
    _test_cancellation.execution_for(state).interrupt({"reason": "Actual Stop while waiting for reviewer"})
    with pytest.raises(RunCancelled):
        await asyncio.wait_for(work, timeout=5)
    assert abandoned.is_set()
    assert len(events(state, "subagent_call_start")) == 1
    phase = runtime_phase.load(state)["phases"][arguments["phase_key"]]
    child_id = phase["dispatch"]["child_run_id"]
    from core.pause import find_child_state
    assert find_child_state(child_id) is None
    summary = json.loads((state.root.parent / child_id / "summary.json").read_text())
    assert summary["status"] == "cancelled"


@pytest.mark.asyncio
async def test_two_callers_during_one_live_child_do_not_create_a_second_executor(tmp_path, monkeypatch):
    state, arguments = prepared_author(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()

    class Slow(NativePhaseReviewer):
        async def chat(self, messages, **kwargs):
            if not self.turns:
                entered.set()
                await release.wait()
            return await super().chat(messages, **kwargs)

    script = Slow(state)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    first = asyncio.create_task(runtime_phase.dispatch_child(state, **arguments))
    await asyncio.wait_for(entered.wait(), timeout=5)
    second = asyncio.create_task(runtime_phase.dispatch_child(state, **arguments))
    await asyncio.sleep(0)
    assert not second.done() and len(events(state, "subagent_call_start")) == 1
    release.set()
    results = await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
    assert results[0]["child_run_id"] == results[1]["child_run_id"]
    assert script.turns == 2 and len(events(state, "subagent_call_start")) == 1


def test_runtime_service_read_only_does_not_invent_a_human_parent_promise(tmp_path, monkeypatch):
    from core.state import State
    from core.side_effect_contract import promised_read_only
    from core.pause import find_child_state
    from core.bootstrap import bootstrap
    bootstrap()
    parent = State.new("_orchestrator", tmp_path / "runs", session_id="host-work")
    parent.hook_state["_callable_nodes"] = ["_curator"]
    receipt = parent.save_artifact("manuscript", "actual_host_subject", "Actual host-owned source subject")
    subject = parent.read_artifact(receipt["id"])
    calls = []

    class ReadOnlyChild:
        async def chat(self, messages, **kwargs):
            phase = runtime_phase.load(parent)["phases"]["host_read"]
            child = find_child_state(phase["dispatch"]["child_run_id"])
            calls.append(child.run_id)
            assert promised_read_only(child) is not None
            assert promised_read_only(parent) is None
            return LLMResponse(content="Actual read-only host service result", tool_calls=[], finish_reason="stop", usage={})

    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: ReadOnlyChild())
    result = asyncio.run(runtime_phase.dispatch_child(parent, phase_key="host_read", request_identity="host-request",
        subject_identity={"artifact_id": receipt["id"], "version": subject["version"], "content_hash": subject["content_hash"]},
        node_type="_curator", node_inputs={}, read_only=True))
    assert result["child_run_id"] == calls[0] and len(calls) == 1
    assert promised_read_only(parent) is None


def test_saved_child_result_recovery_also_closes_its_actual_phase_event(tmp_path, monkeypatch):
    state, arguments = prepared_author(tmp_path)
    script = NativePhaseReviewer(state)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: script)
    actual_append = state.append_transcript
    failed = False

    def append(kind, **payload):
        nonlocal failed
        if kind == "runtime_phase_finished" and not failed:
            failed = True
            raise OSError("Result saved before phase-finished event")
        return actual_append(kind, **payload)

    monkeypatch.setattr(state, "append_transcript", append)
    with pytest.raises(OSError, match="before phase-finished"):
        asyncio.run(runtime_phase.dispatch_child(state, **arguments))
    saved = runtime_phase.load(state)["phases"][arguments["phase_key"]]
    assert saved["result"] and not saved.get("finished_event_recorded")
    for _ in range(2):
        result = asyncio.run(runtime_phase.dispatch_child(state, **arguments))
        assert result["child_run_id"] == saved["dispatch"]["child_run_id"]
    assert runtime_phase.load(state)["phases"][arguments["phase_key"]]["finished_event_recorded"]
    assert len(events(state, "runtime_phase_finished")) == len(events(state, "subagent_call_start")) == 1
    assert script.turns == 2
