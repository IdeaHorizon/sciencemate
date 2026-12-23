"""A fresh attempt must change the work, without inventing user instructions or results."""

import asyncio
import json

import httpx
import pytest

from core import cancellation, llm
from core import continuous_research as research
from core import research_progress as progress
from core.agent_loop import run_loop
from core.harness import NodeHarness
from core.llm import LLMHTTPError, LLMMessage
from core.state import State
from tests.test_continuous_research import (
    PlatformSession,
    _FakeLLM,
    call,
    done,
    execute,
    reset_policy,  # noqa: F401
)
from tests.test_continuous_research_turn_recovery import advance, ongoing
from tests.test_stop_severs_inflight_generation import _client, _HungClient, _HungStreamCM


@pytest.fixture
def fast(monkeypatch):
    async def skip(self, delay):
        return False

    monkeypatch.setattr(PlatformSession, "_park_until_woken", skip)


@pytest.mark.asyncio
async def test_same_bytes_renamed_after_each_turn_trigger_a_real_tool_change(tmp_path, fast):
    responses = []
    for i in range(7):
        responses.extend(
            [
                call("write_file", f"copy-{i}", path=f"notes/{i}.md", content="同一段推导"),
                done(f"已更新第 {i} 份结果"),
            ]
        )
    responses.extend(
        [
            call("write_file", "new", path="notes/test.md", content="独立反例"),
            done("已核实"),
            done("继续"),
        ]
    )
    model = _FakeLLM(responses)
    result = await execute(tmp_path, model, max_turns=9)
    assert result["stop_reason"] == "turn_limit" and result["unattended_turns"] == 9
    offered = [{tool["function"]["name"] for tool in options["tools"]} for _, options in model.seen]
    assert "runtime_control" in offered[12] and "run_node" in offered[14]
    assert "write_file" not in offered[14] and "runtime_control" not in offered[14]
    assert "runtime_control" in offered[15] and "runtime_control" in offered[16]
    assert next(tmp_path.rglob("test.md")).read_text() == "独立反例"


@pytest.mark.asyncio
async def test_reworded_polls_cannot_hold_the_first_generation_forever(tmp_path, fast):
    responses = [
        call(
            "runtime_control",
            f"wait-{i}",
            action="observe_later",
            external=True,
            check_in_seconds=180 + i,
            reasoning=f"再看一次 {i}",
        )
        for i in range(progress.BATCH_LIMIT)
    ]
    responses += [
        call("runtime_control", "poll", action="jobs"),
        call("write_file", "test", path="notes/control.md", content="对照结果"),
        done("独立核查完毕"),
    ]
    model = _FakeLLM(responses)
    result = await execute(tmp_path, model, max_turns=2)
    assert result["unattended_turns"] == 2 and result["stop_reason"] == "turn_limit"
    assert len(model.seen) == len(responses)
    poll = next(m for m in model.seen[-1][0] if m.tool_call_id == "poll")
    assert json.loads(poll.content)["executed"] is False
    assert next(tmp_path.rglob("control.md")).read_text() == "对照结果"


@pytest.mark.asyncio
async def test_ignored_tool_choice_schedules_one_attributed_offline_check(
    tmp_path, fast, monkeypatch
):
    started = []

    async def child(**kw):
        started.append(kw)
        return dict(
            run_id="audit",
            node_type="analysis",
            status="completed",
            turns=2,
            tokens_used=0,
            artifacts=[],
            missing_required_outputs=[],
            state_dir="",
            final_text_preview="核对现有材料",
        )

    monkeypatch.setattr("core.executor.execute_node", child)
    model = _FakeLLM([done(f"稍后继续 {i}") for i in range(11)])
    result = await execute(tmp_path, model, max_turns=10)
    assert result["unattended_turns"] == 10 and result["stop_reason"] == "turn_limit"
    assert len(started) == 1 and started[0]["node_type"] == "analysis"
    messages = model.seen[-1][0]
    (dispatch,) = [m for m in messages if m.role == "assistant" and m.tool_calls]
    args = json.loads(dispatch.tool_calls[0]["function"]["arguments"])
    assert dispatch.origin == "framework" and args["background"]
    assert args["task_constraints"] == dict(
        external_retrieval=False,
        external_download=False,
        new_experiment_execution=False,
        allowed_callees=["analysis"],
    )
    assert [m.content for m in messages if m.origin == "caller"] == [
        m.content for m in model.seen[0][0] if m.origin == "caller"
    ]
    assert any(m.tool_call_id == dispatch.tool_calls[0]["id"] for m in messages if m.role == "tool")


def test_watch_bound_to_request_and_actual_returns(tmp_path):
    state = ongoing(tmp_path)
    returned = dict(
        child_status="completed",
        child_node_type="literature",
        child_run_id="lit",
        current_delivery={"workspace_paths": ["notes/check.md"]},
    )
    for i in range(progress.RECONSIDER):
        research.note_child(state, {}, {**returned, "child_run_id": f"other-{i}"})
        advance(state, busy=True)
    assert research.needs_action(state)
    state.unattended_submission_id = "resume-same"
    assert not research.needs_action(state)
    research.resume_assignment(state)
    assert research.needs_action(state)
    assert progress.independent_check(state, []) is None
    research.note_child(state, {}, dict(returned, current_delivery={"artifact_ids": ["new"]}))
    assert not research.needs_action(state)
    for _ in range(3):
        advance(state, cause="output_limit")
    assert research.needs_action(state) and not research.current_replan(state)
    state.hook_state["human_intake_ref"] = {"id": "different"}
    assert not research.needs_action(state)


@pytest.mark.asyncio
async def test_pending_child_with_changing_scratchpad_returns_to_parent(tmp_path, monkeypatch):
    from core.bootstrap import bootstrap

    bootstrap()
    parent = ongoing(tmp_path)
    child = State.new("experiment", tmp_path / "runs", project_id=parent.project_id)
    cancellation.begin(child).attach(cancellation.begin(parent))
    model = _FakeLLM(
        [call("write_scratchpad", f"wait-{i}", content=f"waiting {i}") for i in range(30)]
    )
    harness = NodeHarness(
        node_type="experiment", system_prompt="go", tools=["write_scratchpad"], max_turns=0
    )
    result = await run_loop(harness, child, [LLMMessage(role="user", content="go")], model)
    assert result.terminal_cause == "research_unresolved"
    assert len(model.seen) < 30


@pytest.mark.asyncio
@pytest.mark.parametrize("unsupported", [True, False])
async def test_required_action_and_compatibility_fallback(monkeypatch, unsupported):
    requests = []

    async def send(self, payload, **options):
        requests.append(payload["tool_choice"])
        if unsupported and len(requests) == 1:
            raise LLMHTTPError(422, "unsupported tool_choice")
        return {"choices": [{"message": {"content": "check"}, "finish_reason": "stop"}]}

    monkeypatch.setenv("LLM_STREAM", "0")
    monkeypatch.setattr(llm.LLMClient, "_post_with_retry", send)
    await _client().chat(
        [LLMMessage(role="user", content="go")],
        require_action=True,
        tools=[{"type": "function", "function": {"name": "read_file"}}],
    )
    assert requests == (["required", "auto"] if unsupported else ["required"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload", ["{}", "not-json", '{"choices":[{"delta":{"tool_calls":[{"index":0}]}}]}']
)
async def test_empty_data_keepalives_cannot_hide_a_dead_stream(monkeypatch, payload):
    async def lines(self):
        while True:
            await asyncio.sleep(0.002)
            yield "data: " + payload

    monkeypatch.setattr(_HungStreamCM, "aiter_lines", lines)
    monkeypatch.setattr(httpx, "AsyncClient", _HungClient)
    with pytest.raises(httpx.ReadTimeout):
        await asyncio.wait_for(_client()._consume_stream({}, timeout=0.03), 1)


@pytest.mark.asyncio
async def test_endless_trickle_or_slot_wait_is_a_recoverable_generation_error(
    tmp_path, monkeypatch
):
    state = ongoing(tmp_path)
    cancellation.begin(state)
    client = _client()
    cancelled = asyncio.Event()

    async def trickle(*args, **options):
        try:
            while True:
                await asyncio.sleep(0.002)
        finally:
            cancelled.set()

    monkeypatch.setattr(llm.LLMClient, "_chat_bound", trickle)
    with cancellation.bind_run(state), pytest.raises(httpx.ReadTimeout) as timeout:
        await asyncio.wait_for(
            client.chat([LLMMessage(role="user", content="go")], timeout=0.02), 2
        )
    assert cancelled.is_set() and llm.is_transient_provider_error(timeout.value)
    assert not state.execution.signal
    assert "research_generation_timeout" in state.transcript_path.read_text()


@pytest.mark.asyncio
async def test_steady_poll_only_provider_cannot_veto_the_independent_check(
    tmp_path, fast, monkeypatch
):
    from core import tool_registry
    from core.bootstrap import bootstrap

    bootstrap()
    started = []

    async def observe(state, **kwargs):
        started.append(kwargs)
        return {"status": "success"}

    monkeypatch.setitem(tool_registry._REGISTRY.executors, "run_node", observe)
    responses = [done("核对中") for _ in range(8)]
    responses += [call("runtime_control", "only-poll", action="jobs"), done("继续复核")]
    model = _FakeLLM(responses)
    result = await execute(tmp_path, model, max_turns=9)
    assert len(started) == 1 and result["stop_reason"] == "turn_limit"
    messages = model.seen[-1][0]
    first = next(i for i, m in enumerate(messages) if m.tool_call_id == "only-poll")
    intervention = next(
        i for i, m in enumerate(messages) if m.origin == "framework" and m.tool_calls
    )
    assert first < intervention and json.loads(messages[first].content)["executed"] is False
    assert messages[intervention + 1].tool_call_id == messages[intervention].tool_calls[0]["id"]


def test_no_delegation_outside_grant_or_after_mode_change(tmp_path):
    from core import callee_policy
    from core.research_intake import record_human_input

    state = ongoing(tmp_path)
    state.project_root = tmp_path
    record_human_input(state, "研究样本量对检验功效的影响")
    harness = NodeHarness(
        node_type="_orchestrator",
        system_prompt="check",
        tools=["run_node"],
        callable_nodes=["analysis"],
    )
    callee_policy.bind(state, harness)
    schemas = [{"function": {"name": "run_node"}}]
    for _ in range(progress.RECONSIDER):
        advance(state)
    for _ in range(3):
        progress.recovery_tools(state, schemas)
    state._parent_callable_nodes = []
    assert progress.independent_check(state, schemas) is None
    state._parent_callable_nodes = ["analysis"]
    state.hook_state["autonomy_mode"] = "unattended"
    assert not progress.needs_action(state)
    assert progress.independent_check(state, schemas) is None
    state.hook_state["autonomy_mode"] = research.MODE
    state._child_dispatches = {"existing": {"node_type": "analysis", "background": True}}
    assert not progress.independent_check(state, schemas)
    state._child_dispatches["existing"]["finished"] = {"status": "success"}
    assert progress.independent_check(state, schemas)
    assert not progress.independent_check(state, schemas)


def test_changed_progress_reports_alone_trigger_verification_without_rejecting_science(tmp_path):
    state = ongoing(tmp_path)
    for i in range(progress.BATCH_LIMIT):
        records = [
            dict(
                name="write_file",
                args=dict(content=f"已进行 {i} 次迭代"),
                result=dict(status="success"),
            )
        ]
        due = progress.note_batch(state, records)
    assert due and research.needs_action(state)
    assert "独立检查" in advance(state, calls=records)
    assert not research.current_replan(state)
    tools = [{"function": {"name": name}} for name in ("write_file", "read_file")]
    assert progress.recovery_tools(state, tools) == [tools[1]]
    assert not research.needs_action(state)
    for i in range(2 * progress.BATCH_LIMIT):
        assert not progress.note_batch(
            state,
            [dict(name="run_bash", result=dict(status="success"))],
            calculation={"console_sha256": str(i)},
        )
    assert not research.needs_action(state)
