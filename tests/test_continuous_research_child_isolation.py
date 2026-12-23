"""Suspended child effects must remain attached to their exact native dispatch."""
import asyncio
import json

import pytest

from core import cancellation, child_dispatch, continuous_research, research_isolation
from core.agent_loop import _persist_messages_checkpoint
from core.conversation_store import UnconfirmedToolOutcome, unresolved_tool_calls, write_snapshot
from shared.tools import run_node as owner
from tests.test_child_dispatch_continuation import bound_pair, complete
from tests.test_continuous_research import reset_policy


@pytest.fixture
def study(bound_pair):
    parent, child, messages, args = bound_pair
    parent.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    cancellation.begin(parent)
    return parent, child, messages, args


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["grandchild", "receipt"])
async def test_rejoin_original_child_after_unknown_without_restarting(study, monkeypatch, interruption):
    parent, child, messages, args = study
    calls = []

    async def original(**kwargs):
        calls.append(kwargs["resume_run_id"])
        raise UnconfirmedToolOutcome("grandchild outcome unknown")

    monkeypatch.setattr("core.executor.execute_node", original)
    if interruption == "receipt":
        child.append_transcript("run_end", status="completed")
    result = await owner._recover_run_node(args, state=parent, tool_call_id="same-call")
    receipt = result["result"]
    assert receipt["outcome"] == "unknown" and receipt["do_not_resubmit"]
    assert receipt["child_run_id"] == child.run_id and receipt["dispatch_id"] == "d"
    messages[1].content = owner._compact_run_node_result(json.dumps(receipt))
    assert unresolved_tool_calls(messages) == {"same-call": "run_node"}
    _persist_messages_checkpoint(parent, messages, turn=2)
    assert "finished" not in child_dispatch.checkpoint(parent)["child_dispatches"]["d"]
    complete(child)
    recovered = await owner._recover_run_node(args, state=parent, tool_call_id="same-call")
    assert recovered["result"]["child_run_id"] == child.run_id
    assert recovered["result"]["child_status"] == "completed"
    assert calls == ([child.run_id] if interruption == "grandchild" else [])


@pytest.mark.asyncio
async def test_background_unknown_does_not_release_handle_or_claim_delivery(study, monkeypatch):
    parent, child, messages, _ = study
    saved = child_dispatch.checkpoint(parent)
    saved["child_dispatches"]["d"].update(background=True, owner_tool="run_node")
    parent._child_dispatches = saved["child_dispatches"]
    parent.hook_state["pending_service_results"] = [dict(node_type=child.node_type, dispatch_id="d")]
    messages[1].content = json.dumps({"status": "started_background"})
    _persist_messages_checkpoint(parent, messages, turn=2)
    original = owner._resume_child_dispatch

    async def unavailable(state, record):
        return dict(physical_outcome="unconfirmed", do_not_resubmit=True,
                    child_run_id=record["child_run_id"], dispatch_id="d")

    monkeypatch.setattr(owner, "_resume_child_dispatch", unavailable)
    for _ in range(2):
        await child_dispatch.resume_background(parent)
        await asyncio.gather(*parent.execution.pending_tasks)
    assert child_dispatch.unconfirmed_background(parent) == {"background:d": child.node_type}
    assert parent.hook_state["pending_service_results"]
    assert len(parent.hook_state["injected_messages"]) == 1
    monkeypatch.setattr(owner, "_resume_child_dispatch", original)
    complete(child)
    await child_dispatch.resume_background(parent)
    await asyncio.gather(*parent.execution.pending_tasks)
    assert not child_dispatch.checkpoint(parent)["child_dispatches"]
    assert not parent.hook_state["_unconfirmed_tool_calls"]
    assert not parent.hook_state["pending_service_results"]


@pytest.mark.asyncio
async def test_parallel_recovery_keeps_siblings_and_unstarted_slots_separate(study, monkeypatch):
    parent, child, messages, _ = study
    args = {"jobs": [{"node_type": "_curator"}] * 3, "max_parallel": 3}
    messages[0].tool_calls[0]["function"].update(name="run_nodes_parallel", arguments=json.dumps(args))
    saved = child_dispatch.checkpoint(parent)
    saved["child_dispatches"]["d"]["slot"] = 1
    previous = dict(status="success", child_run_id="finished")
    saved["child_dispatches"]["sibling"] = dict(saved["child_dispatches"]["d"], dispatch_id="sibling",
                                                  slot=0, child_run_id="finished", finished=previous)
    write_snapshot(parent.root / "messages_checkpoint.json", saved)
    resumed, launched = [], []

    async def resume(state, record):
        resumed.append(record["child_run_id"])
        if len(resumed) == 1:
            await asyncio.sleep(0.01)
            raise UnconfirmedToolOutcome("action not yet confirmed")
        return {"status": "success", "child_run_id": record["child_run_id"]}

    async def launch(state, **kw):
        launched.append(kw["_call_slot"])
        return {"status": "success", "child_run_id": "new"}

    monkeypatch.setattr(owner, "_resume_child_dispatch", resume)
    monkeypatch.setattr(owner, "_run_node_tool", launch)
    monkeypatch.setattr(research_isolation, "blocked", lambda *args: False)
    result = await owner._recover_run_nodes_parallel(args, state=parent, tool_call_id="same-call")
    batch = result["result"]
    assert batch["outcome"] == "unknown" and batch["do_not_resubmit"]
    assert batch["unknown_dispatch_ids"] == ["d"] and batch["failures"] == 0
    assert [row["status"] for row in batch["results"]] == ["success", "interrupted", "deferred"]
    assert not launched
    messages[1].content = json.dumps(batch)
    assert unresolved_tool_calls(messages) == {"same-call": "run_nodes_parallel"}
    recovered = await owner._recover_run_nodes_parallel(args, state=parent, tool_call_id="same-call")
    assert [r["child_run_id"] for r in recovered["result"]["results"]] == ["finished", child.run_id, "new"]
    assert launched == [2] and resumed == [child.run_id, child.run_id]


@pytest.mark.asyncio
async def test_parallel_unknown_before_semaphore_release_and_nested_dispatch_check(study, monkeypatch):
    parent, child, _, _ = study
    cancellation.begin(child).attach(parent.execution)
    pending = []

    async def launch(state, **kw):
        pending.append(kw["_call_slot"])
        return dict(status="interrupted", outcome="unknown", do_not_resubmit=True, dispatch_id="original")

    monkeypatch.setattr(research_isolation, "blocked", lambda *args: False)
    nested = owner._run_node_tool
    monkeypatch.setattr(owner, "_run_node_tool", launch)
    batch = await owner._run_nodes_parallel(child, [{"node_type": "literature"}] * 3, max_parallel=1)
    assert pending == [0] and batch["unknown_dispatch_ids"] == ["original"]
    assert [row["status"] for row in batch["results"]] == ["interrupted", "deferred", "deferred"]
    monkeypatch.setattr(research_isolation, "blocked", lambda *args: True)
    result = await nested(child, node_type="literature", task="重复现场")
    assert result["executed"] is False and not result["child_started"]
    batch = await owner._run_nodes_parallel(child, [{"node_type": "literature"}], max_parallel=1)
    assert pending == [0] and batch["results"][0]["executed"] is False


@pytest.mark.asyncio
async def test_running_sibling_guarded_before_parallel_batch_finishes(study, monkeypatch):
    parent, sibling, _, _ = study
    cancellation.begin(sibling).attach(parent.execution)
    parent.hook_state["_current_tool_call_id_being_executed"] = "batch"
    started = asyncio.Event()
    guarded = []

    async def launch(state, **kw):
        if kw["_call_slot"] == 0:
            await started.wait()
            return dict(status="interrupted", outcome="unknown", do_not_resubmit=True, dispatch_id="d")
        started.set()
        await asyncio.sleep(0)
        guarded.append(research_isolation.blocked(sibling, "remote_exec", {"resource_id": "r"}))
        return dict(status="success")

    monkeypatch.setattr(owner, "_run_node_tool", launch)
    batch = await owner._run_nodes_parallel(parent, [{"node_type": "literature"}] * 2, max_parallel=2)
    assert guarded == [True] and batch["successes"] == 1
    assert parent.hook_state["_unconfirmed_tool_calls"] == {"batch": "run_nodes_parallel"}


@pytest.mark.asyncio
async def test_unbound_uncertain_child_is_not_a_new_dispatch(study, monkeypatch):
    parent, _, _, args = study
    parent._child_dispatches["d"].pop("child_run_id")
    saved = child_dispatch.checkpoint(parent)
    saved["child_dispatches"] = parent._child_dispatches
    write_snapshot(parent.root / "messages_checkpoint.json", saved)

    async def unresolved(**kwargs):
        raise UnconfirmedToolOutcome("no usable child id")

    monkeypatch.setattr("core.executor.execute_node", unresolved)
    first = await owner._recover_run_node(args, state=parent, tool_call_id="same-call")
    assert first["result"]["outcome"] == "unknown"
    assert child_dispatch.checkpoint(parent)["child_dispatches"]["d"]["unconfirmed"]

    async def forbidden(**kwargs):
        pytest.fail("uncertain dispatch was reissued without a bound child")

    monkeypatch.setattr("core.executor.execute_node", forbidden)
    later = await owner._recover_run_node(args, state=parent, tool_call_id="same-call")
    assert later["result"]["dispatch_id"] == "d" and later["result"]["do_not_resubmit"]


@pytest.mark.asyncio
async def test_live_coordinator_preserves_original_handle_and_routes_independent_work(tmp_path, monkeypatch):
    from core.llm import LLMMessage
    from core.state import State
    from tests.test_continuous_research import call, done, execute
    from tests.test_platform_runtime import _FakeLLM

    launched = []
    scopes = []

    async def child_executor(**kw):
        parent = kw["parent_state"]
        child = State.new("literature", parent.root.parent, project_id=parent.project_id,
                          session_id=parent.session_id)
        child.parent_dispatch_id = kw["parent_dispatch_id"]
        cancellation.begin(child).attach(parent.execution)
        kw["on_state_ready"](child)
        launched.append((kw["node_inputs"]["task"], child.run_id, parent))
        if len(launched) == 1:
            action = call("remote_exec", "job", resource_id="r", command="original")
            research_isolation.remember(child, action.tool_calls[0])
            _persist_messages_checkpoint(child, [LLMMessage(role="assistant", tool_calls=action.tool_calls)], turn=1)
            child.execution.finish("interrupted")
            raise UnconfirmedToolOutcome("external outcome unknown")
        scopes.append([research_isolation.blocked(child, "remote_exec", {"resource_id": resource})
                       for resource in ["r", "other"]])
        child.execution.finish("completed")
        return dict(run_id=child.run_id, node_type="literature", status="completed", turns=2, tokens_used=0,
                    artifacts=[], missing_required_outputs=[], state_dir="", final_text_preview="完成独立核查")

    monkeypatch.setattr("core.executor.execute_node", child_executor)
    llm = _FakeLLM([
        call("run_node", "first", node_type="literature", node_inputs={"task": "检查样本偏差"}),
        call("run_node", "repeat", node_type="literature", task="检查样本偏差"),
        call("run_node", "other", node_type="literature", node_inputs={"task": "复核试验设计"}),
        done("已完成独立核查")])
    result = await execute(tmp_path, llm, max_turns=1)
    assert result["stop_reason"] == "turn_limit"
    assert [job[0] for job in launched] == ["检查样本偏差", "复核试验设计"]
    assert scopes == [[True, False]]
    _, original, parent = launched[0]
    assert research_isolation.held_names(parent) == {"first": "run_node"}
    dispatch, = child_dispatch.checkpoint(parent)["child_dispatches"].values()
    assert dispatch["child_run_id"] == original and dispatch["unconfirmed"]


@pytest.mark.asyncio
async def test_compaction_cannot_turn_a_held_dispatch_into_a_new_call(study, monkeypatch):
    parent, child, messages, args = study
    research_isolation.remember(parent, messages[0].tool_calls[0])
    _persist_messages_checkpoint(parent, [], turn=3)
    complete(child)

    async def forbidden(**kwargs):
        pytest.fail("compaction reissued a held action")

    monkeypatch.setattr("core.executor.execute_node", forbidden)
    receipt = await owner._recover_run_node(args, state=parent, tool_call_id="same-call")
    assert receipt["result"]["child_run_id"] == child.run_id
    saved = child_dispatch.checkpoint(parent)
    saved["research_holds"]["same-call"]["dispatch_ids"] = ["d", "missing-sibling"]
    for remaining in (saved["child_dispatches"], {}):
        saved["child_dispatches"] = remaining
        write_snapshot(parent.root / "messages_checkpoint.json", saved)
        assert await owner._recover_run_node(args, state=parent, tool_call_id="same-call") is None
        batch = await owner._recover_run_nodes_parallel({"jobs": [args]}, state=parent, tool_call_id="same-call")
        assert batch is None


@pytest.mark.asyncio
async def test_a_live_original_is_observed_without_waiting_for_exit(study, monkeypatch):
    parent, child, _, args = study
    monkeypatch.setattr(owner, "run_has_live_executor", lambda run_id: run_id == child.run_id)
    result = await asyncio.wait_for(
        owner._recover_run_node(args, state=parent, tool_call_id="same-call"), timeout=1)
    assert result["result"]["outcome"] == "unknown"
    assert result["result"]["child_run_id"] == child.run_id
    assert child_dispatch.checkpoint(parent)["child_dispatches"]["d"]["unconfirmed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edge", ["child", "background", "grandchild", "resumed_parent", "finalizer", "wrapper"])
async def test_unknown_after_answer_returns_to_research_without_finalizing_pending_work(
    tmp_path, monkeypatch, edge
):
    from unittest.mock import AsyncMock
    from core import pause, pause_driver, tool_registry
    from core.agent_loop import _pause_loop
    from core.llm import LLMMessage
    from core.state import State
    from tests.test_a_repaused_child_keeps_its_parent_continuation import _paused_family, _harness
    from tests.test_continuous_research import done, call
    from tests.test_continuous_research_isolation import script, request, UNKNOWN

    middle, child, _ = await _paused_family(tmp_path, False)
    parent = middle
    middle_ctx = pause.get_paused_run(middle.run_id)
    leaf = pause.get_paused_run(child.run_id)
    if edge in {"grandchild", "resumed_parent"}:
        parent = State.new("_orchestrator", tmp_path / "runs")
        middle.node_type = middle_ctx.harness.node_type = "analysis"
        middle.depth = 1
        child.depth = 2
        middle.parent_run_id = middle_ctx.parent_run_id = parent.run_id
        middle_ctx.parent_tool_call_id = "outer"
        outer = call("run_node", "outer", node_type="analysis").tool_calls[0]
        payload = dict(status="pause", child_run_id=middle.run_id, pause_event=leaf.pause_event.to_dict())
        messages = [
            LLMMessage(role="user", content="继续"),
            LLMMessage(role="assistant", content="", tool_calls=[outer]),
            LLMMessage(role="tool", name="run_node", tool_call_id="outer", content=json.dumps(payload)),
        ]
        _pause_loop(_harness("_orchestrator"), parent, messages, AsyncMock(), outer, payload,
                    turn=1, all_tool_calls=[], max_turns=5)
    parent.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    cancellation.begin(parent)
    top = pause.get_paused_run(parent.run_id)

    def bind(up, down, dispatch_id):
        down.state.parent_dispatch_id = dispatch_id
        cancellation.begin(down.state).attach(up.state.execution)
        pause.register_active(pause.ActiveRunInfo(down.run_id, down.state.node_type, down.state, up.run_id))
        up.state._child_dispatches = {dispatch_id: dict(
            child_run_id=down.run_id, dispatch_id=dispatch_id, call_id=down.parent_tool_call_id,
            node_type=down.state.node_type, background=edge == "background", execution={},
        )}
        _persist_messages_checkpoint(up.state, up.messages, turn=1)

    if parent is not middle:
        bind(top, middle_ctx, "outer-id")
    bind(middle_ctx, leaf, "inner-id")
    if edge == "background":
        pause.clear_pause(parent.run_id)
        leaf.parent_tool_call_id = None
        monkeypatch.setitem(owner._BG_PAUSED_CONTINUATIONS, child.run_id,
                            dict(parent_state=parent, dispatch_id="inner-id"))
    faulty = middle_ctx if edge == "resumed_parent" else leaf
    faulty.harness.tools.append("remote_exec")
    if edge not in {"finalizer", "wrapper"}:
        faulty.llm.chat = AsyncMock(side_effect=[script(request())])
    top.llm.chat = AsyncMock(side_effect=[done("继续独立核查")])
    launch = AsyncMock(return_value=dict(UNKNOWN))
    monkeypatch.setitem(tool_registry._REGISTRY.executors, "remote_exec", launch)
    monkeypatch.setattr(tool_registry.get_tool("run_node"), "interrupted_recovery", AsyncMock(return_value=None))
    finalize = AsyncMock(return_value=None)
    if edge == "finalizer":
        finalize.side_effect = UnconfirmedToolOutcome("completion check has no receipt")
    if edge == "wrapper":
        def completed(*args, **kwargs):
            pause.unregister_active(child.run_id, status="completed")
        finalize.side_effect = completed
        monkeypatch.setattr(child_dispatch, "finish_paused_tool",
                            AsyncMock(side_effect=UnconfirmedToolOutcome("outer owner pending")))
    answer = AsyncMock(return_value="继续")
    try:
        text = await pause_driver.drive_pause_chain(ask_fn=answer, finalize_fn=finalize)
        assert answer.await_count == 1
        if edge in {"finalizer", "wrapper"}:
            assert not launch.await_count and finalize.await_count == 1
        else:
            assert launch.await_count == 1
            assert all(c.args[0] is not faulty.state for c in finalize.await_args_list)
        assert not pause.list_paused() and not owner.run_has_live_executor(faulty.run_id)
        assert research_isolation.blocked(parent, "remote_exec", dict(resource_id="gpu"))
        assert not research_isolation.blocked(parent, "web_search", dict(query="alternative"))
        if edge == "background":
            assert "background:inner-id" in parent.hook_state["_unconfirmed_tool_calls"]
            assert child.run_id not in owner._BG_PAUSED_CONTINUATIONS
        else:
            assert text == "继续独立核查"
            key = "parent-call" if middle is parent else "outer"
            assert research_isolation.held_names(parent) == {key: "run_node"}
            assert key in child_dispatch.checkpoint(parent)["research_holds"]
    finally:
        pause.clear_all()
