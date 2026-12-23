"""Continuation must not depend on one child's wait or the wording of a question."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import chat
from core import cancellation, continuous_research, pause, pause_driver, session_driver
from core.coordinator_turn import record
from core.state import State
from platform_runtime import PlatformSession
from tests.test_continuous_research import _FakeLLM, call, done, execute, reset_policy  # noqa: F401


@pytest.mark.asyncio
async def test_rewording_human_only_questions_cannot_pin_one_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    model = _FakeLLM(
        [
            *(
                call(
                    "request_human_input",
                    f"ask-{i}",
                    question=f"期刊 {i} 可以吗？",
                    human_decision_reason="需要本人决定",
                )
                for i in range(3)
            ),
            call("write_file", "control", path="notes/control.md", content="独立对照"),
            done("已完成对照。"),
        ]
    )
    result = await execute(tmp_path, model, max_turns=2)
    assert result["unattended_turns"] == 2 and result["stop_reason"] == "turn_limit"
    assert not pause.list_paused()
    messages = model.seen[3][0]
    assert any("改做独立检验" in str(m.content) for m in messages)
    receipts = [json.loads(m.content) for m in messages if m.role == "tool"]
    assert len(receipts) == 3 and all(
        r["error_code"] == "human_input_unavailable" for r in receipts
    )
    assert any(p.read_text() == "独立对照" for p in tmp_path.rglob("control.md"))


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["lost", "user_first", "user_last"])
async def test_only_unwatched_work_can_be_automatically_readopted(tmp_path, monkeypatch, order):
    async def interrupted(self, seconds):
        if order == "user_first":
            self.stop_now(author="user")
        self.stop_because_no_one_is_watching(alone_for_s=65)
        if order == "user_last":
            self.stop_now(author="user")
        return True

    monkeypatch.setattr(PlatformSession, "_park_until_woken", interrupted)
    model = _FakeLLM([done("需要进一步分析。")])
    result = await execute(tmp_path, model, max_turns=2)
    assert result["status"] == "cancelled"
    assert (result.get("stop_reason") == "no_watcher") == (order == "lost")
    assert len(model.seen) == 1


@pytest.mark.asyncio
async def test_inbox_arriving_before_park_is_not_lost(tmp_path):
    session = object.__new__(PlatformSession)
    session.state = State.new("_orchestrator", tmp_path)
    session.state.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    cancellation.begin(session.state)
    session._wake = asyncio.Event()
    session._wake.set()
    assert await asyncio.wait_for(session._park_until_woken(900), timeout=1)
    assert not await session._park_until_woken(0.002)


@pytest.mark.asyncio
async def test_response_stall_cannot_inherit_outage_delay_or_idle_child_sleep(
    tmp_path,
    monkeypatch,
    research_under_way,
):
    state = State.new("_orchestrator", tmp_path / "runs", project_id="p")
    state.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    cancellation.begin(state)
    record(state, SimpleNamespace(terminal_cause="model_finished", status="completed"))
    for _ in range(16):
        action = await session_driver.next_action(state, "还有下一步。", reason="completed")
        assert action.kind == "prompt" and 0 < action.delay_s <= chat._FOLLOWUP_BACKOFF_MAX_S
    for _ in range(9):
        outage = await session_driver.next_action(state, "", reason="turn_error")
    assert outage.delay_s > chat._FOLLOWUP_BACKOFF_MAX_S

    release = asyncio.Event()
    task = state.execution.create_task(release.wait())
    monkeypatch.setattr(continuous_research, "needs_action", lambda _: True)
    monkeypatch.setattr(chat, "_FOLLOWUP_BACKOFF_MAX_S", 0.01)
    try:
        await session_driver._wait_research_children(state)
        observation = await asyncio.wait_for(session_driver._wait_research_children(state), 1)
        assert observation["budget_seconds"] == 0.01 and not task.done()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", [False, True])
async def test_auto_answer_leaves_live_job_in_background_with_its_original_handle(
    tmp_path,
    monkeypatch,
    lost,
):
    from core.agent_loop import _persist_messages_checkpoint
    from core.conversation_store import UnconfirmedToolOutcome
    from shared.tools import run_node
    from tests.test_a_repaused_child_keeps_its_parent_continuation import _paused_family

    parent, child, _ = await _paused_family(tmp_path, False)
    parent.hook_state.update(
        continuous_loop=True,
        autonomy_mode=continuous_research.MODE,
        pending_service_results=[dict(node_type="experiment", dispatch_id="d")],
    )
    parent.unattended_submission_id = "active"
    session_driver.apply_autonomy(parent)
    cancellation.begin(parent)
    cancellation.begin(child).attach(parent.execution)
    leaf = pause.get_paused_run(child.run_id)
    leaf.parent_tool_call_id = None
    child.parent_dispatch_id = "d"
    pause.register_active(pause.ActiveRunInfo(child.run_id, child.node_type, child, parent.run_id))
    parent._child_dispatches = {
        "d": dict(
            child_run_id=child.run_id,
            dispatch_id="d",
            call_id="job",
            node_type="experiment",
            background=True,
        )
    }
    _persist_messages_checkpoint(parent, [], turn=1)
    monkeypatch.setitem(
        run_node._BG_PAUSED_CONTINUATIONS,
        child.run_id,
        dict(
            parent_state=parent,
            node_type="experiment",
            dispatch_id="d",
            node_inputs={},
            child_harness=leaf.harness,
            autoresolved_note=None,
        ),
    )
    # Real permission handling settles relays directly. An unrelated, live
    # coordinator decision must remain untouched when the child gets an answer.
    pause_driver._settle_relays(leaf)
    assert not pause.get_paused_run(parent.run_id).resume_recorded
    assert (parent.root / "pause_pending.json").exists()
    pause.clear_pause(parent.run_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def still_busy(*args, **kwargs):
        entered.set()
        await release.wait()
        if lost:
            raise UnconfirmedToolOutcome("dispatch d")
        return done("已核实")

    async def finalize(*args, **kwargs):
        pause.unregister_active(child.run_id, status="completed")
        return dict(run_id=child.run_id, status="completed")

    leaf.llm.chat = AsyncMock(side_effect=still_busy)
    monkeypatch.setattr(run_node, "_finish_child", lambda *a, **kw: dict(status="success"))
    try:
        text = await asyncio.wait_for(
            pause_driver.drive_pause_chain(
                ask_fn=pause_driver._answer_unless_a_person_must, finalize_fn=finalize
            ),
            2,
        )
        assert not text and not pause.list_paused()
        assert entered.is_set() and not release.is_set()
        assert parent.hook_state["pending_service_results"]
        assert {t.get_name() for t in parent.execution.pending_tasks} == {"child-dispatch:d"}
    finally:
        release.set()
        await asyncio.gather(*parent.execution.pending_tasks)
    assert not run_node.run_has_live_executor(child.run_id)
    assert child.run_id not in run_node._BG_PAUSED_CONTINUATIONS
    assert bool(parent.hook_state["pending_service_results"]) == lost
    assert bool(parent.hook_state.get("_unconfirmed_tool_calls")) == lost
    assert leaf.llm.chat.await_count == 1


@pytest.mark.asyncio
async def test_background_question_during_backoff_is_handled_before_next_rpc_turn(
    tmp_path,
    monkeypatch,
):
    resolved = []
    card = SimpleNamespace(run_id="late-question", parent_run_id=None)

    async def register_after_schedule(self, seconds):
        if not resolved:
            pause.register_pause(card)
        return False

    async def resolve(state, orphans):
        assert orphans == [card]
        pause.clear_pause(card.run_id)
        resolved.append(card)
        return True

    monkeypatch.setattr(PlatformSession, "_park_until_woken", register_after_schedule)
    monkeypatch.setattr(pause_driver, "resolve_orphan_pauses", resolve)
    model = _FakeLLM([done("继续。"), done("已补对照。")])
    result = await execute(tmp_path, model, max_turns=2)
    assert result["stop_reason"] == "turn_limit"
    assert resolved == [card] and len(model.seen) == 2


def test_repeated_empty_replies_keep_exact_replay_but_no_hour_long_sleep(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs")
    state.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    for _ in range(10):
        replay, delay = chat._continuous_followup(state, "", reason="void_turn")
        assert replay == chat._VOID_RETRY_PROMPT
        assert 0 < delay <= 120


@pytest.mark.asyncio
@pytest.mark.parametrize("status,attempts", [(503, 2), (401, 1), (None, 1)])
async def test_task_file_only_retries_transient_provider_errors(
    tmp_path,
    monkeypatch,
    status,
    attempts,
):
    from cli import chat as cli
    from core.bootstrap import bootstrap
    from core.loader import load_harness

    bootstrap()
    state = chat._make_or_load_orchestrator_state(None, tmp_path / "runs")
    state.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    task = tmp_path / "task.txt"
    task.write_text("检查假设前提")
    history = []

    class Provider(_FakeLLM):
        async def chat(self, messages, **kwargs):
            history.append(list(messages))
            if len(history) == 1:
                error = RuntimeError("provider offline")
                error.status = status
                raise error
            chat._set_continuous_loop(state, False)
            return done("已核实前提")

    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    args = SimpleNamespace(task_file=task, json_output=True, continuous=True)
    exit_code = await asyncio.wait_for(
        cli._run_non_interactive_task(
            args=args,
            state=state,
            harness=load_harness("_orchestrator"),
            messages=[],
            llm=Provider([]),
            chat_state=chat.ChatState(),
            mcp_clients=[],
            saved_term=None,
        ),
        timeout=4,
    )
    assert len(history) == attempts
    assert exit_code == (0 if status == 503 else 1)
    if attempts == 2:
        assert sum(m.content == "检查假设前提" for m in history[1]) == 1
        assert any(chat._is_continuous_turn(m.content) for m in history[1])
    assert not state._active_research_task_file


@pytest.mark.asyncio
async def test_running_legacy_assignment_before_first_intake_keeps_its_deadline(
    tmp_path, monkeypatch
):
    from tests.test_research_deadline import contract
    from tests.test_science_goal import legacy_worker, policy

    monkeypatch.setattr("core.research_situation.research_under_way", lambda _: False)
    state = State.new("_orchestrator", tmp_path / "runs", project_id="project")
    state.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    state.research_deadline = contract(500)
    goal = legacy_worker(state, state.root)
    assert goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    assert goal.running and not state.hook_state.get("human_intake_ref")
    assert (await session_driver.next_action(state, "完成", reason="completed")).kind == "prompt"
    goal.declare(policy(2, enabled=False))
    assert (
        await session_driver.next_action(state, "完成", reason="completed")
    ).reason == "science_goal_inactive"
    state.research_deadline = contract(-1)
    assert (
        await session_driver.next_action(state, "完成", reason="completed")
    ).reason == "research_deadline"


@pytest.mark.asyncio
async def test_unsettled_old_review_does_not_require_endless_redispatch(
    tmp_path,
    monkeypatch,
    research_under_way,
):
    state = State.new("_orchestrator", tmp_path / "runs", project_id="project")
    state.hook_state.update(continuous_loop=True, autonomy_mode=continuous_research.MODE)
    old_review = dict(producing_run_id="earlier", decision_state="awaiting_human", stalled=False)
    monkeypatch.setattr(chat, "_continuous_pending_post_node_flows", lambda *args: [old_review])
    monkeypatch.setattr(
        chat,
        "_continuous_unresolved_terminal_producers",
        lambda *args: [dict(status="missing_terminal_record")],
    )
    completed = SimpleNamespace(terminal_cause="model_finished", status="completed")
    record(state, completed)
    for i in range(continuous_research._RECONSIDER_AFTER):
        continuous_research.note_turn(state, completed)
        action = await session_driver.next_action(state, f"等待评审 {i}", reason="completed")
    assert "直到 status=completed" not in action.prompt
    assert "不得把待核查产物当成结论" in action.prompt
    assert "不要重复呈递" in action.prompt and "立即重新调研文献" in action.prompt
    assert old_review["decision_state"] == "awaiting_human"
