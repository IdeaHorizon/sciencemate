"""The coordinator explains research decisions before dispatch, in its own words."""

import json

import pytest

from core import cancellation, result_review
from core.coordinator_update import explain
from core.llm import LLMMessage, LLMResponse, framework_notice, opening_system_prompt
from core.loader import load_harness
from core.research_deadline import ResearchTimeExpired
from core.research_intake import record_human_input
from tests import test_result_review
from tests.test_orchestrator_speaks_before_dispatching import _state

project = test_result_review.project
blocked_input = test_result_review.blocked_input


def _call(args, name="run_node"):
    return {
        "id": "probe",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def _events(state):
    return [json.loads(line) for line in state.transcript_path.read_text().splitlines()]


class Speaker:
    def __init__(self, text):
        self.text = text
        self.requests = []

    def spawn_silent(self):
        return self

    async def chat(self, messages, **kwargs):
        self.requests.append((messages, kwargs))
        return LLMResponse(
            content=self.text,
            tool_calls=[],
            usage={"total_tokens": 19},
            finish_reason="stop",
            reasoning_content="PRIVATE_REASONING",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("already_spoke", [False, True])
async def test_silent_call_gets_one_public_explanation_without_rewriting_the_exchange(
    tmp_path, monkeypatch, already_spoke
):
    import chat

    state = _state(tmp_path)
    history = [
        opening_system_prompt("PRIVATE_SYSTEM"),
        LLMMessage(role="user", content="验证剪枝结论能否外推"),
        LLMMessage(role="assistant", content="上次只测试了从头训练的小模型。"),
    ]
    purpose = "核对预训练模型能否加载，暂不开始测量。"
    call = _call({"node_type": "literature", "task": purpose})
    text = (
        "现有结论只覆盖从头训练的小模型。我先查预训练权重的可用性，才知道能否检验结论的适用范围。"
    )
    speaker = Speaker(text)
    initial = text if already_spoke else None

    class Coordinator:
        calls = 0

        def spawn_silent(self):
            return speaker

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(
                    content=initial, tool_calls=[call], usage={}, finish_reason="tool_calls"
                )
            assert self.calls == 2
            (owner,) = [m for m in messages if m.tool_calls]
            assert owner.tool_calls == [call] and owner.content == initial
            assert sum(m.tool_call_id == "probe" for m in messages) == 1
            return LLMResponse(
                content="权重未取得，仍然无法判断。", tool_calls=[], usage={}, finish_reason="stop"
            )

    async def child(**kwargs):
        assert kwargs["node_inputs"]["task"] == purpose
        return {"run_id": "lookup-child", "status": "incomplete", "artifacts": []}

    monkeypatch.setattr("core.executor.execute_node", child)
    coordinator = Coordinator()
    await chat._run_one_turn_raw(
        state, load_harness("_orchestrator"), history, coordinator, "继续验证。"
    )
    rows = _events(state)
    assert coordinator.calls == 2
    assert [
        r["event"]
        for r in rows
        if r["event"]
        in {"llm_response", "coordinator_update", "node_dispatched", "subagent_call_end"}
    ] == [
        "llm_response",
        *([] if already_spoke else ["coordinator_update"]),
        "node_dispatched",
        "subagent_call_end",
        "llm_response",
    ]
    if already_spoke:
        assert not speaker.requests
        return
    ((prompt, options),) = speaker.requests
    assert len(prompt) == 2 and options["tools"] is None and options["max_retries"] == 0
    packet = json.loads(prompt[1].content)
    assert packet["planned_work"] == [{"node": "literature", "question": purpose}]
    assert "继续验证" in packet["user_requests"][-1] and "小模型" in packet["prior_reply"]
    (note,) = [r for r in rows if r["event"] == "coordinator_update"]
    assert note["content"] == text and note["usage"]["total_tokens"] == 19
    assert "PRIVATE" not in json.dumps(note) and purpose not in str(note)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["stop", "literature", "analysis"])
async def test_same_blocker_never_chooses_the_next_node(project, monkeypatch, decision):
    from core.agent_loop import run_loop

    state, _ = project
    child, summary = blocked_input(state)
    record_human_input(state, "继续检验结论在预训练模型上能否复现。")
    summary["blockers"] = [{"category": "missing_input", "summary": "Zenodo DNS lookup timed out"}]
    (child.root / "summary.json").write_text(json.dumps(summary))
    state.hook_state["_review_returns"] = {
        child.run_id: result_review.resource_review(state, child.run_id)
    }
    state.hook_state["_callable_nodes"] = ["analysis", "literature"]
    task = "先检查能否下载并加载预训练权重。"
    call = _call({"node_type": "experiment", "task": task, "node_inputs": {"log": "PRIVATE_INPUT"}})
    receipt = {
        "child_run_id": child.run_id,
        "child_status": "blocked",
        "blockers": summary["blockers"],
        "all_child_artifacts": ["PRIVATE_ARTIFACT"],
    }
    messages = [
        opening_system_prompt("PRIVATE_SYSTEM"),
        LLMMessage("user", "继续核对。"),
        framework_notice("PRIVATE_FRAMEWORK"),
        LLMMessage(role="assistant", tool_calls=[call]),
        LLMMessage(role="tool", name="run_node", tool_call_id="probe", content=json.dumps(receipt)),
    ]
    text = (
        "Zenodo 域名解析超时，预训练权重没拿到，复现实验还没开始。"
        "我让分析先评估替代权重能否保留原来的对照。"
    )
    speaker = Speaker(text)
    dispatches = []

    class Coordinator:
        calls = 0

        def spawn_silent(self):
            return speaker

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                assert not dispatches and not speaker.requests
                assert not any(r["event"] == "node_dispatched" for r in _events(state))
                (offer,) = result_review.offers(state)
                assert any(offer["assessment_ref"] in (m.content or "") for m in messages)
                if decision != "stop":
                    args = {"node_type": decision, "task": "核实能否保留原对照。"}
                    if decision == "analysis":
                        args["assessment_ref"] = offer["assessment_ref"]
                    return LLMResponse(
                        content=None if decision == "analysis" else "我先核对原文的权重来源。",
                        tool_calls=[{**_call(args), "id": "choice"}],
                        finish_reason="tool_calls",
                        usage={},
                    )
            assert self.calls <= 2
            return LLMResponse(
                content="目前缺少可比较的预训练权重。",
                tool_calls=[],
                finish_reason="stop",
                usage={},
            )

    async def execute_node(**kwargs):
        dispatches.append(kwargs["node_type"])
        return {
            "run_id": "selected-child",
            "status": "incomplete",
            "artifacts": [],
            "final_text_preview": "训练域不同，不能直接比较。",
        }

    monkeypatch.setattr("core.executor.execute_node", execute_node)
    await run_loop(load_harness("_orchestrator"), state, messages, Coordinator())
    assert dispatches == ([] if decision == "stop" else [decision])
    assert not (state.root / "runtime_phases.json").exists()
    if decision != "analysis":
        assert not speaker.requests
        return
    ((prompt, _),) = speaker.requests
    packet = json.loads(prompt[1].content)
    assert "PRIVATE" not in prompt[1].content
    assert "预训练" in packet["user_requests"][-1]
    assert packet["previous_work"] == [
        {
            "node": "experiment",
            "question": task,
            "report": "",
            "status": "blocked",
            "blockers": ["Zenodo DNS lookup timed out"],
        }
    ]
    assert packet["planned_work"] == [{"node": "analysis", "question": "核实能否保留原对照。"}]
    update, tool, dispatch = [
        r
        for r in _events(state)
        if r["event"] in {"coordinator_update", "tool_call", "node_dispatched"}
    ]
    assert update["content"] == text
    assert tool["name"] == "run_node" and tool["args"]["assessment_ref"]
    assert dispatch["node_type"] == "analysis" and state.tokens_used == 19


@pytest.mark.asyncio
async def test_no_new_assessment_without_an_explicit_valid_coordinator_call(project):
    from core import runtime_phase
    from shared.tools.run_node import _run_node_tool

    state, _ = project
    child, _ = blocked_input(state)
    request = result_review.resource_review(state, child.run_id)
    state.hook_state["_review_returns"] = {child.run_id: request}
    messages = []
    result_review.present(state, messages)
    result_review.present(state, messages)
    assert len(messages) == 1
    (choice,) = result_review.offers(state)
    result = await _run_node_tool(
        state, node_type="analysis", assessment_ref=choice["assessment_ref"]
    )
    assert result["error_code"] == "invalid_assessment_dispatch"
    with pytest.raises(ValueError, match="explicit run_node"):
        await runtime_phase.dispatch_child(
            state,
            phase_key="assessment/must-not-run",
            request_identity="invalid",
            subject_identity=result_review._review_identity(request),
            node_type="analysis",
            node_inputs=request["node_inputs"],
            read_only=False,
        )
    assert not runtime_phase.load(state)["phases"]
    record_human_input(state, "不要继续之前的任务。")
    with pytest.raises(result_review.AssignmentChanged):
        result_review.select(state, choice["assessment_ref"])
    assert not any(r["event"] == "node_dispatched" for r in _events(state))


@pytest.mark.asyncio
async def test_parallel_questions_are_grouped_and_an_unavailable_model_never_invents_copy(tmp_path):
    state = _state(tmp_path)
    jobs = [
        {
            "node_type": "experiment",
            "node_inputs": {"research_question": "查外推边界", "secret": "PRIVATE"},
        },
        {"node_type": "analysis", "task": "核对对照组"},
    ]
    call = _call({"jobs": jobs}, "run_nodes_parallel")
    speaker = Speaker("两项核查分别说明结论适用范围和对照组是否可比。")
    await explain(state, [], speaker, 1, call=call)
    ((prompt, _),) = speaker.requests
    assert "PRIVATE" not in prompt[1].content
    assert [x["question"] for x in json.loads(prompt[1].content)["planned_work"]] == [
        "查外推边界",
        "核对对照组",
    ]

    class Unavailable(Speaker):
        async def chat(self, messages, **kwargs):
            raise TimeoutError("PRIVATE")

    await explain(state, [], Unavailable(""), 2, call=call)
    await explain(state, [], Speaker('{"task": "PRIVATE"}'), 3, call=call)
    assert [r.get("content") for r in _events(state)] == [speaker.text, None, ""]
    assert "PRIVATE" not in state.transcript_path.read_text()
    assert state.tokens_used == 38


@pytest.mark.asyncio
async def test_stop_deadline_and_changed_request_are_respected(tmp_path):
    state = _state(tmp_path)
    call = _call({"node_type": "experiment", "task": "测量有效性"})

    class Superseded(Speaker):
        async def chat(self, messages, **kwargs):
            state.hook_state["_supervision_user_version"] = 1
            return await super().chat(messages, **kwargs)

    await explain(state, [], Superseded("旧任务的说明。"), 1, call=call)
    assert not _events(state)[-1]["content"]
    state.research_deadline = {"closeout_at": "2020-01-01T00:00:00+00:00"}
    speaker = Speaker("过期的回答。")
    with pytest.raises(ResearchTimeExpired):
        await explain(state, [], speaker, 1, call=call)
    state.research_deadline = None
    cancellation.request(state, reason="stop", requested_by="user")
    with pytest.raises(cancellation.RunCancelled):
        await explain(state, [], speaker, 1, call=call)
    assert not speaker.requests


@pytest.mark.asyncio
async def test_serial_dispatches_in_one_response_wait_for_the_previous_receipt(
    tmp_path, monkeypatch
):
    import chat

    state = _state(tmp_path)
    calls = [
        _call({"node_type": "literature", "task": "核对预训练数据来源"}),
        {**_call({"node_type": "analysis", "task": "核查训练域是否可比"}), "id": "compare"},
    ]
    speaker = Speaker("来源只列出一个训练域，接下来要核实对照组是否匹配。")

    class Coordinator:
        def spawn_silent(self):
            return speaker

        async def chat(self, messages, **kwargs):
            if not any(m.tool_call_id == "compare" for m in messages):
                return LLMResponse(
                    content="要检验外推能力，我先查模型的训练数据来自哪里。",
                    tool_calls=calls,
                    finish_reason="tool_calls",
                    usage={},
                )
            return LLMResponse(
                content="缺少跨域证据。", tool_calls=[], finish_reason="stop", usage={}
            )

    async def child(**kwargs):
        return {
            "run_id": "research-child",
            "status": "incomplete",
            "artifacts": [],
            "final_text_preview": "来源只列出一个训练域。",
        }

    monkeypatch.setattr("core.executor.execute_node", child)
    await chat._run_one_turn_raw(
        state, load_harness("_orchestrator"), [], Coordinator(), "能否外推到其他领域？"
    )
    ((prompt, _),) = speaker.requests
    packet = json.loads(prompt[1].content)
    assert packet["planned_work"] == [{"node": "analysis", "question": "核查训练域是否可比"}]
    assert packet["previous_work"][0]["report"] == "来源只列出一个训练域。"
    assert [
        r["event"]
        for r in _events(state)
        if r["event"] in {"node_dispatched", "coordinator_update"}
    ] == ["node_dispatched", "coordinator_update", "node_dispatched"]
