"""Exercise the platform continuation boundary, not just the model instructions."""
from types import SimpleNamespace

import pytest

import chat
from core import continuous_research as research, job_wait
from core.coordinator_turn import identity, record
from core.llm import LLMResponse
from core.state import State
from tests.test_continuous_research import (
    _FakeLLM, call, done, execute, reset_policy,  # noqa: F401
)
from tests.test_harness_owns_job_wait import (
    ScriptedLLM, bridge, execute as tool, harness, job_id, remote_call, reply, state_at,  # noqa: F401
)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "部分推导"])
async def test_a_truncation_cannot_be_settled_by_a_second_text_only_turn(tmp_path, monkeypatch, body):
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    cutoff = LLMResponse(content=body, tool_calls=[], finish_reason="length", usage={"total_tokens": 5})
    llm = _FakeLLM([cutoff] * 3 + [
        call("runtime_control", "check", action="jobs"), done("核对原作业。"), done("继续推导。"),
    ])
    result = await execute(tmp_path, llm, max_turns=3)
    assert result["unattended_turns"] == 3 and result["stop_reason"] == "turn_limit"
    retry = llm.seen[3][0]
    assert any("先保存中间公式" in str(m.content) for m in retry)
    assert not any("没有给用户任何可见回复" in str(m.content) for m in retry)
    assert any(m.role == "tool" and m.tool_call_id == "check" for m in llm.seen[-1][0])


@pytest.mark.asyncio
async def test_an_explicit_cap_still_applies_after_empty_truncation(tmp_path):
    cutoff = LLMResponse(content="", tool_calls=[], finish_reason="length", usage={})
    llm = _FakeLLM([cutoff] * 3)
    result = await execute(tmp_path, llm, max_turns=1)
    assert result["bounded"] and result["stop_reason"] == "turn_limit"
    assert len(llm.seen) == 3


def ongoing(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", project_id="research")
    state.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True, continuous_phase="running",
                            human_intake_ref={"id": "scope-1"})
    state.unattended_submission_id = "original"
    return state


def advance(state, *, cause="model_finished", calls=(), busy=False):
    turn = SimpleNamespace(terminal_cause=cause, status="completed" if cause == "model_finished" else "incomplete",
                           tool_calls=calls)
    record(state, turn)
    research.note_turn(state, turn)
    return research.followup(state, status="continue", repeated=False, stalls=0, stop_key=None, busy=busy)


@pytest.mark.asyncio
async def test_empty_protocol_failure_preserves_the_host_receipt(tmp_path):
    state = ongoing(tmp_path)
    failure = SimpleNamespace(terminal_cause="protocol_circuit_break", status="failed", final_text="")
    record(state, failure)
    messages = []
    text = await chat._finalize_reply(failure, None, state, messages, _FakeLLM([]))
    assert "未完成" in text and not messages
    assert state.hook_state["coordinator_turn"]["cause"] == "protocol_circuit_break"


def test_progress_chatter_cannot_hide_stalled_design_or_retire_live_work(tmp_path):
    state = ongoing(tmp_path)
    research.report_blocker(state, "原假设失效", [], "")
    old = research.dispatch_stage(state)
    research.note_child(state, {"replan_stage": old}, dict(
        child_status="completed", child_run_id="lit", child_node_type="literature",
        current_delivery={"artifact_ids": ["survey"]},
    ))
    assert research.current_replan(state)["step"] == "analysis"
    for _ in range(research._RECONSIDER_AFTER + 1):
        advance(state, cause="output_limit")
    assert research.current_replan(state)["step"] == "analysis"
    for _ in range(research._RECONSIDER_AFTER):
        prompt = advance(state, calls=[{"name": "runtime_control", "result": {"status": "success"}}], busy=True)
    assert "立即独立重查文献" in prompt
    assert research.current_replan(state)["step"] == "analysis"
    prompt = advance(state)
    assert "立即重新调研文献" in prompt and research.dispatch_stage(state)["id"] != old["id"]
    assert chat._continuous_running(state)


def test_new_material_resets_the_counter_and_does_not_authorize_writing(tmp_path):
    state = ongoing(tmp_path)
    for _ in range(research._RECONSIDER_AFTER - 1):
        advance(state)
    advance(state, calls=[{"name": "run_bash", "result": {"status": "success", "published": ["obs.csv"]}}])
    assert not advance(state)
    assert not research.current_replan(state)
    assert "_manuscript_evidence_review" not in state.hook_state


def test_recovery_belongs_to_the_original_request(tmp_path):
    state = ongoing(tmp_path)
    research.report_blocker(state, "材料缺失", [], "")
    state.hook_state["_research_observation"] = dict(owner=identity(state), due=123)
    advance(state)
    state.unattended_submission_id = "automatic-resume"
    assert not research.next_step(state)
    assert "材料缺失" in research.resume_assignment(state)
    assert state.hook_state["_research_observation"]["owner"] == identity(state)
    state.hook_state["human_intake_ref"] = {"id": "new"}
    assert not research.resume_assignment(state)
    assert not research.next_step(state)


@pytest.mark.asyncio
async def test_wait_yields_an_actual_running_job_and_never_submits_twice(tmp_path, monkeypatch, bridge):
    import asyncio
    from pathlib import Path

    requests, receipts = bridge
    state = state_at(tmp_path)
    state.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    monkeypatch.setattr(job_wait, "_RESEARCH_OBSERVATION_S", 0.03)
    key = "bound"
    handle = job_id(key)
    try:
        submit = await tool("remote_job", state, action="submit", resource_id="r", cwd="study", timeout=15,
                            command="while [ ! -f release ]; do sleep .01; done; echo done", idempotency_key=key)
        assert submit["job_id"] == handle
        from core.agent_loop import run_loop
        from core.llm import LLMMessage

        llm = ScriptedLLM(reply(remote_call("wait", job_id=handle, poll_interval_s=600)),
                          reply(content="作业保留，开始独立推导。"))
        turn = await asyncio.wait_for(
            run_loop(harness(), state, [LLMMessage(role="user", content="继续研究")], llm), timeout=5)
        observed = turn.tool_calls[0]["result"]
        assert "独立推导" in turn.final_text
        assert observed["wait_outcome"] == "wait_elapsed_running"
        assert observed["state"] in ("running", "launching") and observed["job_id"] == handle
        assert "勿重复提交" in observed["research_followup"]
        assert not job_wait.load(state)
        (Path(receipts[handle]["cwd"]) / "release").touch()
        monkeypatch.setattr(job_wait, "_RESEARCH_OBSERVATION_S", 5)
        # A recent wait performs one fresh read. Releasing the process does not
        # guarantee its supervisor has already recorded the terminal state.
        async with asyncio.timeout(5):
            while True:
                result = await tool("remote_job", state, action="wait", resource_id="r",
                                    job_id=handle, poll_interval_s=0.02)
                assert result["job_id"] == handle
                assert result["request_digest"] == observed["request_digest"]
                if result["state"] not in ("launching", "running"):
                    break
                assert result["wait_outcome"] == "wait_elapsed_running"
                await asyncio.sleep(0.02)
        assert result["state"] == "succeeded"
        assert [a for _, a, _ in requests if a != "status"] == ["submit"]
    finally:
        for receipt in receipts.values():
            (Path(receipt["cwd"]) / "release").touch()


@pytest.mark.asyncio
async def test_explicit_cap_settles_background_and_includes_late_evidence(tmp_path, monkeypatch):
    import asyncio
    from core import child_dispatch

    recorded = []

    async def slow(**kw):
        parent = kw["parent_state"]
        child = SimpleNamespace(run_id="job", node_type=kw["node_type"])
        child_dispatch.bind(parent, kw["parent_dispatch_id"], child)
        await asyncio.sleep(0.05)
        parent.save_artifact("scratchpad", "control", "补充对照", {})
        recorded.append(str((parent.root / "records.jsonl").resolve()))
        return dict(run_id=child.run_id, node_type=child.node_type, status="completed", turns=1,
                    tokens_used=0, artifacts=[], missing_required_outputs=[], state_dir="", final_text_preview="已检验")

    monkeypatch.setattr("core.executor.execute_node", slow)
    llm = _FakeLLM([call("run_node", "first", node_type="literature", background=True,
                         node_inputs={"task": "检查对照设计"}), done("已派单")])
    result = await execute(tmp_path, llm, max_turns=1)
    assert result["stop_reason"] == "turn_limit" and result["unattended_turns"] == 1
    assert len(recorded) == 1 and recorded[0] in result["artifact_paths"]
