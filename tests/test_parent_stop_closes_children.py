"""Production Stop cancelled the root but left its awaiting children unknown."""

from core import cancellation as _test_cancellation
import asyncio
import json

import pytest

from core.bootstrap import bootstrap
from core.harness import NodeHarness
from core.pause import clear_all, list_active_runs
from core.state import State
from core.tool_registry import execute


@pytest.fixture(autouse=True)
def setup():
    bootstrap()
    clear_all()
    yield
    clear_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("nested,node_type", [(False,"derivation"), (True,"derivation"), (False,"experiment")])
async def test_real_parent_stop_settles_each_accepted_child(tmp_path, monkeypatch, nested, node_type):
    import chat
    import core.executor as executor
    import core.loader as loader
    import core.llm as llm

    root = State.new("_orchestrator", tmp_path)
    root.hook_state["_callable_nodes"] = ["*"]
    ready = asyncio.Event()

    def harness(node_type, **kwargs):
        return NodeHarness(node_type=node_type, system_prompt="test", tools=["run_node"],
                           callable_nodes=["*"], max_turns=2)

    async def loop(harness, state, messages, model, **kwargs):
        if nested and state.node_type == "derivation":
            state.hook_state["_callable_nodes"] = ["*"]
            await execute("run_node", state, node_type="observation", task="Read existing input")
        else:
            ready.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(executor, "load_harness", harness)
    monkeypatch.setattr(loader, "load_harness", harness)
    monkeypatch.setattr(executor, "run_loop", loop)
    monkeypatch.setattr(llm, "LLMClient", lambda: object())
    pending = asyncio.create_task(execute("run_node", root, node_type=node_type, task="Read input"))
    await asyncio.wait_for(ready.wait(), 3)
    children = [info.state for info in list_active_runs()]
    assert len(children) == (2 if nested else 1)
    chat._do_stop_signal(root, reason="actual user Stop", requested_by="user")
    from core.cancellation import RunCancelled
    with pytest.raises(RunCancelled):
        await asyncio.wait_for(pending, 3)
    assert not list_active_runs()
    for child in children:
        summary = json.loads(child.summary_path.read_text())
        assert summary["status"] == "cancelled"
        assert summary["cancel_meta"]["reason"] == "actual user Stop"
        events = [json.loads(line) for line in child.transcript_path.read_text().splitlines()]
        ends = [row for row in events if row.get("event") == "run_end"]
        assert len(ends) == 1 and ends[0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_external_coroutine_interruption_does_not_invent_a_stop(tmp_path, monkeypatch):
    import core.executor as executor
    ready = asyncio.Event()
    seen = []

    async def loop(harness, state, messages, model, **kwargs):
        seen.append(state)
        ready.set()
        await asyncio.Event().wait()

    harness = NodeHarness(node_type="observation", system_prompt="test", tools=[], max_turns=2)
    monkeypatch.setattr(executor, "load_harness", lambda *a, **kw: harness)
    monkeypatch.setattr(executor, "run_loop", loop)
    task = asyncio.create_task(executor.execute_node(node_type="observation", state_dir=tmp_path, llm=object()))
    await asyncio.wait_for(ready.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not seen[0].summary_path.exists()
    assert not list_active_runs()


@pytest.mark.asyncio
async def test_repeated_stop_joins_one_existing_local_cleanup_before_run_end(tmp_path, monkeypatch):
    from core.agent_loop import LoopResult
    from core.executor import finalize_run
    from nodes.experiment.tools import resource_manager

    state = State.new("experiment", tmp_path)
    _test_cancellation.execution_for(state).interrupt({"reason": "actual user Stop"})
    ready, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def cleanup(selected):
        calls.append(selected.run_id)
        ready.set()
        await release.wait()
        return {"status": "observed", "jobs": []}

    monkeypatch.setattr(resource_manager, "stop_owned_local_jobs", cleanup)
    harness = NodeHarness(node_type="experiment", system_prompt="test", tools=[], max_turns=2)
    result = LoopResult(final_text="stopped", turns=0, tool_calls=[], messages=[], status="cancelled")
    pending = asyncio.create_task(finalize_run(state, harness, result, object()))
    await asyncio.wait_for(ready.wait(), 2)
    for _ in range(2):
        pending.cancel()
        await asyncio.sleep(0)
    assert not state.summary_path.exists()
    release.set()
    summary = await asyncio.wait_for(pending, 2)
    assert calls == [state.run_id]
    assert summary["status"] == "cancelled"
    assert summary["cancel_meta"]["local_job_cleanup"]["status"] == "observed"
