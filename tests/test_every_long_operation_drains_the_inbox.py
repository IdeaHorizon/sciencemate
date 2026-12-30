"""Exercise the worker's actual input boundary during child work and approval recovery (#1789)."""
from __future__ import annotations

import asyncio
import json

import pytest

import platform_runtime as runtime
from core import automatic_review, pause
from core.bootstrap import bootstrap
from core.state import State
from tests.test_execution_lifecycle import Answers, answer, call, session, stop


def question(key, *, manual):
    request = call("request_human_input", {
        "question": f"Check phase {key}?", "options": ["Yes", "No"],
        "recommended_option_index": 0,
        "human_decision_reason": "Requires the user's choice" if manual else "",
    })
    request.tool_calls[0]["id"] = key
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("manual,automatic,mode", [
    (False, False, "background"),
    (True, False, "foreground"),
    (True, False, "background"),
    (False, True, "foreground"),
    (True, True, "foreground"),
    (True, True, "background"),
    (True, False, "stop_background"),
])
async def test_steering_replies_arrive_before_the_experiment_finishes(
    tmp_path, monkeypatch, manual, automatic, mode,
):
    bootstrap()
    background = mode != "foreground"
    started, waiting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    dispatches, results = [], []

    async def experiment(*, parent_state, **kwargs):
        child = State.new("experiment", tmp_path / "children")
        child.execution.attach(parent_state.execution)
        pause.register_active(pause.ActiveRunInfo(
            child.run_id, child.node_type, child, parent_run_id=parent_state.run_id,
        ))
        dispatches.append(child.run_id)
        started.set()
        try:
            await release.wait()
            return {"run_id": child.run_id, "node_type": child.node_type, "status": "completed",
                    "state_dir": str(child.root), "artifacts": [], "turns": 1}
        finally:
            pause.unregister_active(child.run_id, status="completed")

    async def review(ctx):
        return automatic_review.Review("option_1", "test decision")

    def emit(kind, **payload):
        if kind == "background_wait":
            waiting.set()
        if kind == "result":
            results.append(payload["request_id"])

    requests = []
    if manual:
        requests.append(question("human", manual=True))
    if automatic:
        requests.append(question("review", manual=False))
    requests.append(call("run_node", {
        "node_type": "experiment", "background": background,
        "node_inputs": {"task": "Check existing simulation"}, "user_note": "Check progress",
    }))
    client = Answers(*requests, answer("one"), answer("two"), answer("three"))
    worker = session(tmp_path, client, ["run_node", "request_human_input"])
    worker.harness.callable_nodes = ["experiment"]
    worker._event_sink = emit
    worker.INTERRUPT_POLL_S = 0.01
    if automatic:
        worker.state.hook_state["autonomy_mode"] = "autonomous"
    monkeypatch.setattr("core.research_situation.research_under_way", lambda state: True)
    monkeypatch.setattr(automatic_review, "review", review)
    monkeypatch.setattr("core.executor.execute_node", experiment)
    monkeypatch.setattr("core.llm.LLMClient", lambda *a, **kw: client)

    def events(name):
        rows = map(json.loads, worker.state.transcript_path.read_text().splitlines())
        return [row for row in rows if row["event"] == name]

    async def send(key):
        await runtime._handle_management_op(worker, "interject", {
            "run_id": "run-1", "message_id": key, "text": f"Check {key}?",
        }, key)

    async def drive():
        first = await worker.turn("turn", "Run experiment")
        if manual:
            assert first["status"] == "paused"
            return await worker.answer("answer", first["pause_id"], "Yes")
        return first

    running = asyncio.create_task(drive())
    try:
        async with asyncio.timeout(5):
            await started.wait()
            if background:
                await waiting.wait()
            await send("q1")
            await send("q2")
            while len(events("inbox_item_consumed")) < 2:
                await asyncio.sleep(0.01)
            assert [e["replies_to_message_id"] for e in events("interrupt_reply")] == ["q1", "q2"]
            assert results == (["turn"] if manual else [])
            assert not running.done()
            if mode == "stop_background":
                await stop(worker)
                assert (await running)["status"] == "cancelled"
            else:
                release.set()
                assert (await running)["status"] == "completed"
        assert len(dispatches) == 1
        assert results == (["turn", "answer"] if manual else ["turn"])
        assert [e["message_id"] for e in events("inbox_item_consumed")] == ["q1", "q2"]
        with pytest.raises(runtime.RequestError, match="no longer accepts") as late:
            await send("late")
        assert late.value.details["reason"] == ("stopping" if mode == "stop_background" else "ended")
        assert not worker._inbox
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)
