"""Host-owned research can make progress while independent services run."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import chat
from core import cancellation, child_dispatch, continuous_research, pause, session_driver
from core.state import State
from tests.test_continuous_research import call, done, execute, reset_policy
from tests.test_platform_runtime import _FakeLLM
from tests.test_research_deadline import contract


@pytest.mark.asyncio
async def test_background_stays_owned_across_turns_and_only_exact_repeat_reuses_it(tmp_path, monkeypatch):
    jobs = []

    async def slow(**kw):
        parent = kw["parent_state"]
        dispatch = kw["parent_dispatch_id"]
        child = SimpleNamespace(run_id=f"job-{len(jobs)}", node_type=kw["node_type"])
        child_dispatch.bind(parent, dispatch, child)
        owner = next(t for t in parent.execution.tasks if t.get_name() == f"child-dispatch:{dispatch}")
        release = asyncio.Event()
        jobs.append((kw["node_inputs"]["task"], parent, dispatch, owner, release))
        await asyncio.wait_for(release.wait(), 5)
        return dict(run_id=child.run_id, node_type=child.node_type, status="completed", turns=2, tokens_used=0,
                    artifacts=[], missing_required_outputs=[], state_dir="", final_text_preview="完成检验")

    pending = []

    class Coordinator(_FakeLLM):
        async def chat(self, messages, **kwargs):
            if len(self.seen) == 4:
                for _, parent, _, owner, release in jobs:
                    release.set()
                    await owner
                    pending.append([e["dispatch_id"] for e in parent.hook_state["pending_service_results"]])
            return await super().chat(messages, **kwargs)

    def literature(key, task="检查样本偏差", **options):
        return call("run_node", key, node_type="literature", background=True, node_inputs={"task": task}, **options)

    monkeypatch.setattr("core.executor.execute_node", slow)
    monkeypatch.setattr(chat, "_CHILD_WAIT_DEFAULT_S", 0.04)
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    llm = Coordinator([literature("first", resume_run_id="fresh"), done("已派单"), literature("again"),
                       literature("other", "检查试验设计"), done("已派出独立任务"), done("核对结果")])
    result = await execute(tmp_path, llm, max_turns=3)
    assert result["stop_reason"] == "turn_limit" and result["unattended_turns"] == 3
    assert [job[0] for job in jobs] == ["检查样本偏差", "检查试验设计"]
    assert any("推进独立" in str(m.content) for m in llm.seen[2][0])
    receipt = next(json.loads(m.content) for m in llm.seen[3][0] if m.role == "tool" and m.tool_call_id == "again")
    assert not receipt["new_child_started"] and receipt["child_run_id"] == "job-0"
    assert receipt["dispatch_id"] == jobs[0][2]
    assert pending == [[jobs[1][2]], []]


@pytest.fixture
def study(tmp_path, monkeypatch, research_under_way):
    monkeypatch.setattr(chat, "_CHILD_POLL_S", 0.005)
    state = State.new("_orchestrator", tmp_path / "runs", project_id="study")
    state.hook_state.update(autonomy_mode=continuous_research.MODE, continuous_loop=True,
                            continuous_phase="running", continuous_check_in_s=21600)
    cancellation.begin(state)
    return state


async def next_action(state):
    return await asyncio.wait_for(session_driver.next_action(state, "阶段进展", reason="completed"), 1)


@pytest.mark.asyncio
async def test_wait_only_when_idle_and_wake_on_evidence_or_completion(study, monkeypatch):
    monkeypatch.setattr(chat, "_CHILD_WAIT_DEFAULT_S", 0.025)
    release = asyncio.Event()
    task = study.execution.create_task(release.wait())
    try:
        assert (await next_action(study)).waited["budget_seconds"] == 0
        action = await next_action(study)
        assert action.kind == "prompt" and action.waited["budget_seconds"] == 0.025
        assert action.waited["woke_on"] == "check_in_elapsed" and not task.done()
        study.save_artifact("scratchpad", "control", "独立检验", {})
        assert (await next_action(study)).waited["budget_seconds"] == 0
        monkeypatch.setattr(chat, "_CHILD_WAIT_DEFAULT_S", 120)
        asyncio.get_running_loop().call_later(0.01, release.set)
        assert (await next_action(study)).waited["woke_on"] == "children_finished"
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["live_pause_pending", "stopped_while_waiting",
                                    "unconfirmed_tool_outcome", "research_deadline"])
async def test_wait_does_not_take_over_after_interrupt(study, reason):
    def interrupt():
        if reason == "stopped_while_waiting":
            chat._set_continuous_loop(study, False)
        elif reason == "live_pause_pending":
            event = SimpleNamespace(metadata={}, options=[], question="q", asking_run_id="job")
            pause.register_pause(SimpleNamespace(run_id="job", pause_event=event))
            pause.claim_driver("job")
        elif reason == "research_deadline":
            study.research_deadline = contract(-5)
        else:
            study.hook_state["_unconfirmed_tool_calls"] = ["job"]

    release = asyncio.Event()
    task = study.execution.create_task(release.wait())
    try:
        assert (await next_action(study)).kind == "prompt"
        asyncio.get_running_loop().call_later(0.01, interrupt)
        action = await next_action(study)
        if reason == "unconfirmed_tool_outcome":
            assert action.kind == "prompt" and "已隔离" in action.prompt
        else:
            assert action.kind == "stop" and action.reason == reason
        assert not task.done()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_reuse_requires_live_handle_same_assignment_and_same_constraints(study):
    from shared.tools.run_node import _active_background

    owner = dict(session="session", submission="rpc1", intake="request")
    stage = dict(id="plan", step="test")
    args = dict(node_type="experiment", project_id=study.project_id, read_only=True)
    study._child_dispatches = {"d": dict(node_type="experiment", child_run_id="child", background=True,
                                          background_owner=owner, replan_stage=stage,
                                          execution=dict(args, parent_dispatch_id="d"))}
    release = asyncio.Event()
    task = study.execution.create_task(release.wait(), name="child-dispatch:d")
    try:
        recovered = dict(owner, submission="rpc2")
        assert _active_background(study, recovered, stage, None, args)["child_run_id"] == "child"
        assert not _active_background(study, dict(owner, intake="new"), stage, None, args)
        assert not _active_background(study, dict(owner, session="other"), stage, None, args)
        assert not _active_background(study, owner, dict(stage, step="review"), None, args)
        assert not _active_background(study, owner, stage, None, dict(args, project_id="other"))
        assert not _active_background(study, owner, stage, None, dict(args, read_only=False))
        assert not _active_background(study, owner, stage, "new-task", args)
    finally:
        release.set()
        await task
    assert not _active_background(study, owner, stage, None, args)


def test_refusal_before_binding_keeps_other_unbound_children_and_their_receipts(study):
    from core.conversation_store import write_snapshot
    from shared.tools.run_node import _report_background_done

    dispatches = {key: dict(node_type="literature", background=True) for key in ("first", "second")}
    study.hook_state["pending_service_results"] = [
        dict(node_type="literature", dispatch_id=key) for key in dispatches]
    write_snapshot(study.root / "messages_checkpoint.json", {"child_dispatches": dispatches})
    _report_background_done(study, "literature", {"status": "error"}, {}, dispatch_id="first")
    saved = child_dispatch.checkpoint(study)
    assert list(saved["child_dispatches"]) == ["second"]
    assert saved["hook_state"]["pending_service_results"] == [{"node_type": "literature", "dispatch_id": "second"}]
    assert saved["hook_state"]["injected_messages"][-1]["source"] == "background_child"
