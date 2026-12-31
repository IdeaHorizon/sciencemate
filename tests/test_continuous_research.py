"""A report is a checkpoint, even when the model says the research is complete."""
import io
import json
from types import SimpleNamespace

import pytest

import chat
from core import continuous_research as research, pause_driver, session_driver
from core.coordinator_turn import record
from core.llm import LLMResponse
from core.pause import clear_all
from core.state import State
from platform_runtime import PlatformSession, serve_jsonl
from shared.lib import dangerous_commands as dc
from tests.test_platform_runtime import _FakeLLM, _write_instruction_files


@pytest.fixture(autouse=True)
def reset_policy():
    clear_all()
    yield
    clear_all()
    session_driver.apply_autonomy(SimpleNamespace(hook_state={}))


def done(text):
    return LLMResponse(content=text, tool_calls=[], finish_reason="stop", usage={"total_tokens": 3})


def call(name, key, **fields):
    return LLMResponse(content=None, finish_reason="tool_calls", usage={"total_tokens": 4},
                       tool_calls=[{"id": key, "type": "function", "function": {
                           "name": name, "arguments": json.dumps(fields)}}])


async def execute(tmp_path, llm, **options):
    home = tmp_path / "isolated-home"
    _write_instruction_files(home, "project-rpc")
    requests = [
        dict(op="init", request_id="init", tenant_id="tenant-test", project_id="project-rpc",
             session_id="session-rpc", home_dir=str(home)),
        dict(op="run_unattended", request_id="study", message="研究样本量对结论的影响",
             authorized_risk_classes=[], autonomy_mode=research.MODE, **options),
        dict(op="terminate", request_id="end"),
    ]
    events = []
    await serve_jsonl(io.StringIO("".join(json.dumps(r) + "\n" for r in requests)),
                      lambda kind, **p: events.append(dict(p, type=kind)), llm=llm)
    assert not [e for e in events if e["type"] == "error"]
    result, = [e["data"] for e in events if e["type"] == "result"]
    return result


@pytest.mark.asyncio
async def test_plan_completion_and_repetition_all_lead_to_action(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    llm = _FakeLLM([done("下一步：补对照和收敛扫描。"), done("稿件已完成。"), done("稿件已完成。"),
                    call("runtime_control", "jobs", action="jobs"), done("已核查作业。")])
    result = await execute(tmp_path, llm, max_turns=4)
    assert result["unattended_turns"] == 4 and result["stop_reason"] == "turn_limit"
    assert result["status"] == "incomplete" and len(llm.seen) == 5
    messages = llm.seen[-1][0]
    assert any("停止重复" in str(m.content) for m in messages)
    assert any("明确下一步" in str(m.content) for m in messages)
    assert not any(m.role == "user" and m.origin == "caller"
                   and "持续科研" in str(m.content) for m in messages)
    assert pause_driver.unattended() and pause_driver.uses_independent_review()
    assert not dc.bypass_enabled() and not dc.PREAUTHORIZED_CATEGORIES


@pytest.mark.asyncio
async def test_old_blocker_reports_cannot_end_the_project(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    report = dict(action="research_blocked", reasoning="唯一原始样本已毁且没有备份",
                  attempted_routes=["核实归档，只有摘要", "检查镜像，无副本"], content="取得原始样本")
    llm = _FakeLLM([call("runtime_control", "first", **report), done("受阻。"),
                    call("runtime_control", "verify", **report), done("确认受阻。"),
                    call("runtime_control", "third", **report), done("无法继续。"),
                    call("runtime_control", "jobs", action="jobs"), done("核对替代数据来源。")])
    result = await execute(tmp_path, llm, max_turns=4)
    assert result["unattended_turns"] == 4 and len(llm.seen) == 8
    assert result["stop_reason"] == "turn_limit"
    for index in (2, 4, 6):
        messages = llm.seen[index][0]
        assert any("立即重新调研文献" in str(m.content) and "唯一原始样本已毁" in str(m.content)
                   for m in messages if m.role != "tool")


def test_only_an_enabled_legacy_block_is_resumed(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", project_id="study")
    state.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True, continuous_phase="blocked",
                            continuous_abort_reason="旧实验已无样品")
    chat._set_continuous_loop(state, True, reset_phase=False)
    assert chat._continuous_running(state)
    assert "旧实验已无样品" in research.next_step(state)
    chat._set_continuous_loop(state, False)
    assert not research.next_step(state)
    assert not chat._continuous_running(state)


@pytest.mark.asyncio
async def test_repeated_external_claims_do_not_park_or_suppress_a_pivot(tmp_path, monkeypatch):
    delays = []

    async def record_delay(self, seconds):
        delays.append(seconds)
        return False

    monkeypatch.setattr(PlatformSession, "_park_until_woken", record_delay)
    responses = [call("runtime_control", "route", action="research_blocked", reasoning="样本已毁")]
    for i in range(3):
        responses += [call("runtime_control", f"wait-{i}", action="observe_later", external=True,
                           check_in_seconds=21600), done("只能等待。")]
    llm = _FakeLLM([*responses, done("重新查阅文献。")])
    result = await execute(tmp_path, llm, max_turns=4)
    assert result["unattended_turns"] == 4 and result["stop_reason"] == "turn_limit"
    assert max(delays, default=0) < 30
    assert not list(tmp_path.rglob("BLOCKED.md"))
    for index in (3, 5, 7):
        messages = llm.seen[index][0]
        assert "立即重新调研文献" in str(messages[-1].content)


@pytest.mark.asyncio
async def test_switching_modes_does_not_keep_an_old_external_wait(tmp_path):
    from shared.tools.library.runtime_control import _runtime_control

    state = State.new("_orchestrator", tmp_path / "runs")
    state.hook_state.update(autonomy_mode="unattended", continuous_loop=True)
    await _runtime_control(state=state, action="observe_later", external=True, check_in_seconds=21600)
    record(state, SimpleNamespace(terminal_cause="model_finished", status="completed"))
    assert chat._turn_disposition(state) == "blocked"
    state.hook_state["autonomy_mode"] = research.MODE
    assert chat._turn_disposition(state) == "continue"


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_request", [False, True])
async def test_earliest_reminder_survives_checkpoint_once_for_its_own_request(tmp_path, monkeypatch, switch_request):
    from core.conversation_store import restore_snapshot, state_snapshot
    from shared.tools.library import runtime_control

    state = State.new("_orchestrator", tmp_path / "runs")
    state.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    state.unattended_submission_id = "original"
    clock = SimpleNamespace(now=100)
    clock.time = lambda: clock.now
    monkeypatch.setattr(runtime_control, "time", clock)
    monkeypatch.setattr(chat, "time", clock)
    secret = "private-reminder-token"
    monkeypatch.setenv("RESEARCH_TOKEN", secret)
    for interval, expected in [(120, 220), (30, 130), (21600, 130)]:
        result = await runtime_control._runtime_control(
            state=state, action="observe_later", external=True, check_in_seconds=interval,
            reasoning=f"验证作业 {interval} 的状态 {secret}")
        assert result["observation"]["reminder_only"]
        assert result["observation"]["remind_at_epoch"] == expected
    assert "scheduled_observation" not in state.hook_state
    assert "continuous_check_in_s" not in state.hook_state

    async def no_model(*args):
        pass

    monkeypatch.setattr(chat, "_build_system_prompt", lambda *_: "host")
    monkeypatch.setattr(chat, "run_loop", no_model)
    snapshot = json.loads(json.dumps(state_snapshot(state)))
    assert secret not in json.dumps(snapshot)
    state.hook_state.clear()
    restore_snapshot(state, snapshot)
    if switch_request:
        state.unattended_submission_id = "different"
    for now in (129, 130, 131):
        clock.now = now
        messages = []
        await chat._run_one_turn_raw(state, None, messages, None, "继续研究", framework_continuation=True)
        reminded = any("复查提醒已到" in str(m.content) for m in messages)
        assert reminded == (now == 130 and not switch_request)
        if reminded:
            assert any("作业 30" in m.content and "不构成授权" in m.content for m in messages)


@pytest.mark.asyncio
async def test_incomplete_history_cannot_suppress_a_new_direction(tmp_path, monkeypatch):
    state = State.new("_orchestrator", tmp_path / "runs")
    state.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    monkeypatch.setattr("core.research_situation.research_under_way", lambda _: True)
    child = State.new("analysis", tmp_path / "runs")
    child.append_transcript("run_start", node_type="analysis")
    assert chat.run_history.child_activity(state.root.parent, project_id=None).any_inflight
    record(state, SimpleNamespace(terminal_cause="model_finished", status="completed"))
    for _ in range(4):
        action = await session_driver.next_action(state, "等待。", reason="completed")
    assert "立即重新调研文献" in action.prompt


def test_replanning_follows_real_returns_and_ignores_stale_work(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", project_id="study")
    state.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True, continuous_phase="running",
                            _manuscript_evidence_review={"goal": "old"})
    assert "重新调研文献" in research.report_blocker(state, "样本缺失", [], "")["research_followup"]
    assert "_manuscript_evidence_review" not in state.hook_state
    looking = {"replan_stage": research.dispatch_stage(state)}
    lit = dict(child_status="completed", child_run_id="lit", child_node_type="literature")
    source = dict(artifact_id="analysis_report__new", version=2, content_hash="phase two")
    assessment = dict(source, direction_choice={"action": "investigate"})
    analysis = dict(lit, child_run_id="assessment", child_node_type="analysis", returned_assessment=assessment)
    test = dict(lit, child_run_id="test", child_node_type="derivation")
    assert not research.note_child(state, {}, lit)
    assert not research.note_child(state, looking, dict(lit, child_status="incomplete"))
    assert not research.note_child(state, looking, analysis)
    assert "新假设" in research.note_child(state, looking, lit)
    assert "重新设计研究" in research.report_blocker(state, "样本缺失", [], "")["research_followup"]
    designing = {"replan_stage": research.dispatch_stage(state)}
    assert not research.note_child(state, looking, analysis)
    assert not research.note_child(state, designing, analysis)
    assert research.dispatch_stage(state)["step"] == "analysis"
    assessment["direction_choice"]["distinguishing_evidence"] = "Measure the boundary shift."
    assert "最小推导" in research.note_child(state, designing, analysis)
    testing = {"replan_stage": research.dispatch_stage(state)}
    assert not research.note_child(state, testing, dict(lit, child_node_type="writing"))
    assert not research.note_child(state, designing, test)
    # An incidental result from the same stage cannot stand in for the new design.
    assert not research.note_child(state, testing, test)
    comparison = dict(source=dict(source, version=1), decision_rule="Boundary shift")
    test["study_comparison_result"] = dict(child_run_id="test", comparison=comparison,
        returned_artifacts=[{"artifact_id": "boundary"}], conformance="not_applicable")
    assert not research.note_child(state, testing, test)
    comparison.update(source=source)
    assert "核对原始结果" in research.note_child(state, testing, test)
    assert not research.next_step(state)
    stop = dict(analysis, returned_assessment=dict(assessment, direction_choice={"action": "stop"}))
    assert not research.note_child(state, {}, stop)
    reviewing = {"replan_stage": research.dispatch_stage(state)}
    assert "重新调研文献" in research.note_child(state, reviewing, stop)
    assert not research.note_child(state, looking, lit)
    state.unattended_submission_id = "another"
    assert not research.next_step(state)
    state.hook_state["autonomy_mode"] = "unattended"
    assert research.report_blocker(state, "样本缺失", [], "")["status"] == "error"


@pytest.mark.asyncio
async def test_repeated_unanswered_question_is_a_route_to_change(tmp_path, monkeypatch):
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 0)
    question = dict(question="选择哪个期刊？", human_decision_reason="需要本人决定")
    llm = _FakeLLM([call("request_human_input", "first", **question),
                    call("request_human_input", "again", **question), done("改为复查实验。")])
    result = await execute(tmp_path, llm, max_turns=2)
    assert result["unattended_turns"] == 2 and len(llm.seen) == 3
    assert any("此路受阻" in str(m.content) for m in llm.seen[-1][0])


@pytest.mark.asyncio
@pytest.mark.parametrize("ongoing,expected", [(True, 205), (False, 200)])
async def test_mode_switch_respects_only_the_current_default_cap(tmp_path, monkeypatch, ongoing, expected):
    attempts = []

    async def turn(self, request_id, message, **options):
        attempts.append(message)
        if len(attempts) == 205 or not ongoing:
            self.declare_authorization([], "unattended")
        return dict(status="completed", final_text="done")

    async def next_action(state, *args, **kwargs):
        if research.enabled(state) or not ongoing:
            return session_driver.SessionAction(kind="prompt", prompt="more")
        return session_driver.SessionAction(kind="stop", reason="current_request_complete")

    monkeypatch.setattr(PlatformSession, "turn", turn)
    monkeypatch.setattr(session_driver, "next_action", next_action)
    result = await execute(tmp_path, _FakeLLM([]))
    assert result["unattended_turns"] == len(attempts) == expected
    assert bool(result.get("bounded")) is not ongoing


@pytest.mark.asyncio
async def test_stall_changes_route_but_respects_unconfirmed_side_effects(tmp_path, monkeypatch):
    state = State.new("_orchestrator", tmp_path / "runs", project_id="study")
    state.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True, continuous_phase="running")
    monkeypatch.setattr("core.research_situation.research_under_way", lambda _: True)
    monkeypatch.setattr(chat, "_CONTINUOUS_MAX_STALLS", 1)
    record(state, SimpleNamespace(terminal_cause="model_finished", status="completed"))
    for _ in range(4):
        action = await session_driver.next_action(state, "done", reason="completed")
        assert action.kind == "prompt"
    assert "stall_livelock" in action.prompt and action.delay_s > 0
    assert "立即重新调研文献" in action.prompt
    assert research.report_blocker(state, "", [], "")["status"] == "error"
    state.hook_state["_unconfirmed_tool_calls"] = ["job"]
    action = await session_driver.next_action(state, "", reason="completed")
    assert action.kind == "prompt" and "已隔离" in action.prompt
    state.hook_state["autonomy_mode"] = "unattended"
    assert (await session_driver.next_action(state, "", reason="completed")).reason == "unconfirmed_tool_outcome"


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["stop", "switch"])
async def test_user_can_interrupt_research_backoff(tmp_path, monkeypatch, interrupt):
    import asyncio
    import subprocess
    from tests.test_parked_unattended_wakes_on_a_message import _QueuedSource

    worktree = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    subprocess.run(["git", "-C", str(worktree), "-c", "user.name=Test", "-c",
                    "user.email=test@example.invalid", "commit", "-qm", "start", "--allow-empty"], check=True)
    monkeypatch.setattr(chat, "_followup_backoff_s", lambda _: 7200)
    source = _QueuedSource([
        dict(op="init", request_id="init", project_id="p", session_id="s", tenant_id="t",
             home_dir=str(tmp_path / "home"), workspace_dir=str(worktree)),
        dict(op="run_unattended", request_id="study", app_binding={"run_id": "study-id"},
             authorized_risk_classes=[], autonomy_mode=research.MODE, message="研究未收敛的原因"),
    ])
    events = []

    def collect(kind, **event):
        events.append(dict(type=kind, **event))
        if kind == "transcript" and event["event"]["event"] == "worker_parked":
            if interrupt == "stop":
                source.send(dict(op="stop", request_id="stop", run_id="study-id", author="tester"))
            else:
                source.send(dict(op="sync", request_id="switch", autonomy_mode="assisted",
                                 authorized_risk_classes=[]))
        if kind in {"result", "error"}:
            source.eof()

    model = _FakeLLM([call("runtime_control", "replan", action="research_blocked", reasoning="原假设失败"),
                      done("下一步：重新选题。")])
    await asyncio.wait_for(serve_jsonl(source, collect, llm=model), timeout=15)
    assert not [e for e in events if e["type"] == "error"]
    result, = [e["data"] for e in events if e["type"] == "result"]
    assert result["status"] == ("cancelled" if interrupt == "stop" else "completed")
    assert len(model.seen) == 2
