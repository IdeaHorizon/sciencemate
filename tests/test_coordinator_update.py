"""The coordinator can explain new evidence without narrating every dispatch."""

import asyncio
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
async def test_first_dispatch_alone_does_not_add_a_request_or_rewrite_native_speech(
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
        "node_dispatched",
        "subagent_call_end",
        "llm_response",
    ]
    assert not speaker.requests
    first = next(r for r in rows if r["event"] == "llm_response")
    assert (first["content"] or "") == (initial or "")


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
    assert "阻碍" in packet["update_reason"] and "decision_scope" not in packet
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
    tool, update, dispatch = [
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
    receipt = _receipt(child_status="completed", returned_assessment={"finding": "缺少配对对照。"})
    await explain(state, [receipt], speaker, 1, call=call)
    ((prompt, _),) = speaker.requests
    assert "PRIVATE" not in prompt[1].content
    assert [x["question"] for x in json.loads(prompt[1].content)["planned_work"]] == [
        "查外推边界",
        "核对对照组",
    ]

    class Unavailable(Speaker):
        async def chat(self, messages, **kwargs):
            raise TimeoutError("PRIVATE")

    # Replaying this dispatch is silent. New user assignments can speak again.
    await explain(state, [receipt], speaker, 2, call=call)
    assert len(speaker.requests) == 1
    record_human_input(state, "接着核实第二个问题。")
    await explain(state, [receipt], Unavailable(""), 2, call=call)
    record_human_input(state, "请核实第三个问题。")
    await explain(state, [receipt], Speaker('{"task": "PRIVATE"}'), 3, call=call)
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

    receipt = _receipt(child_status="blocked", blockers=[{"summary": "缺少输入。"}])
    await explain(state, [receipt], Superseded("旧任务的说明。"), 1, call=call)
    assert not _events(state)[-1]["content"]
    state.research_deadline = {"closeout_at": "2020-01-01T00:00:00+00:00"}
    speaker = Speaker("过期的回答。")
    with pytest.raises(ResearchTimeExpired):
        await explain(state, [receipt], speaker, 1, call=call)
    state.research_deadline = None
    cancellation.request(state, reason="stop", requested_by="user")
    with pytest.raises(cancellation.RunCancelled):
        await explain(state, [], speaker, 1, call=call)
    assert not speaker.requests


@pytest.mark.asyncio
async def test_serial_dispatch_does_not_turn_a_private_child_preview_into_speech(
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
    assert speaker.requests == []
    assert [
        r["event"]
        for r in _events(state)
        if r["event"] in {"node_dispatched", "coordinator_update"}
    ] == ["node_dispatched", "node_dispatched"]


def _receipt(**row):
    return LLMMessage(role="tool", name="run_node", tool_call_id="probe",
                      content=json.dumps(row, ensure_ascii=False))


@pytest.mark.asyncio
async def test_native_reply_before_a_read_also_covers_the_next_silent_dispatch(
    tmp_path, monkeypatch
):
    from core.agent_loop import run_loop

    state = _state(tmp_path)
    messages = [
        opening_system_prompt("PRIVATE_SYSTEM"),
        LLMMessage("user", "复核对照组。"),
        LLMMessage("assistant", tool_calls=[_call({"node_type": "analysis", "task": "核实对照"})]),
        _receipt(child_status="completed", returned_assessment={"finding": "缺少配对对照。"}),
    ]
    note = "第二组缺少配对对照，暂时不能判断差异。"
    speaker = Speaker("重复提醒缺少对照。")
    replies = iter([
        (note, [{**_call({}, "list_artifacts"), "id": "read"}]),
        (None, [{**_call({"node_type": "analysis", "task": "复查第二组。"}), "id": "double"}]),
        ("未找到可用的对照。", []),
    ])

    class Coordinator:
        def spawn_silent(self):
            return speaker

        async def chat(self, messages, **kwargs):
            text, calls = next(replies)
            return LLMResponse(content=text, tool_calls=calls, usage={},
                               finish_reason="tool_calls" if calls else "stop")

    async def child(**kwargs):
        return {"run_id": "followup", "status": "incomplete", "artifacts": []}

    monkeypatch.setattr("core.executor.execute_node", child)
    await run_loop(load_harness("_orchestrator"), state, messages, Coordinator())
    assert [e["name"] for e in _events(state) if e["event"] == "tool_call"] == [
        "list_artifacts", "run_node"
    ]
    assert state.hook_state["_coordinator_updates"]["said"] == [note]
    assert not speaker.requests


@pytest.mark.asyncio
async def test_retries_of_the_same_gate_measurement_only_explain_the_new_assessment(tmp_path):
    # A completed calculation was mentioned again in a rejected dispatch, a
    # blocked retry and the eventual handoff. Only the assessment changed.
    state = _state(tmp_path)
    question = "剪枝会改变遗忘效果吗？"
    record_human_input(state, question)
    messages = [LLMMessage(role="user", content=question)]
    finding = "两组相差 1.375 个百分点，未达到 5 个百分点。"
    speaker = Speaker("差异不足 5 个百分点，后续对照没有启动，顺序问题还没有检验。")
    for turn, receipt in enumerate([
        _receipt(status="success", final_text_preview=finding),
        _receipt(status="error", error_code="rejected", child_status="error"),
        _receipt(status="blocked", error_code="science_goal_amended"),
        _receipt(status="success", child_status="completed",
                 returned_assessment={"finding": finding, "study_action": "stop"}),
        _receipt(status="success", child_status="completed",
                 returned_assessment={"finding": finding, "study_action": "stop", "version": 2}),
    ], start=4):
        messages.append(receipt)
        call = _call({"node_type": "analysis" if turn < 7 else "writing",
                      "task": f"处理第 {turn} 轮。\nPRIVATE\n{finding}"})
        messages.append(LLMMessage(role="assistant", tool_calls=[call]))
        await explain(state, messages, speaker, turn, call=call)
    ((prompt, options),) = speaker.requests
    assert options["tools"] is None and options["max_retries"] == 0
    assert "PRIVATE" not in prompt[1].content
    packet = json.loads(prompt[1].content)
    assert packet["user_requests"][-1] == question
    assert packet["previous_work"][0]["report"] == finding
    assert packet["previous_work"][0]["study_action"] == "stop"
    assert "没有启动" in packet["decision_scope"] and "没测" in packet["update_reason"]
    note, = _events(state)
    assert note["event"] == "coordinator_update" and note["turn"] == 7
    assert note["content"] == speaker.text and note["usage"]["total_tokens"] == 19
    assert "PRIVATE" not in str(note)


@pytest.mark.asyncio
async def test_same_value_with_new_evidence_or_overturned_conclusion(tmp_path, monkeypatch):
    from core.ledger import sha256_text

    state = _state(tmp_path)
    call = _call({"node_type": "writing", "task": "核对比较的结论。"})
    finding = "两组相差 1.375 个百分点。"
    speaker = Speaker(finding)
    record = {}
    monkeypatch.setattr(state, "read_deposited_artifact", lambda _: record)

    async def assess(turn, evidence, disposition):
        content = f"PRIVATE reasoning {turn}"
        pin = {"artifact_id": f"PRIVATE_analysis_{turn}", "content_hash": sha256_text(content),
               "version": turn}
        observation = {"sha256": sha256_text(evidence), "status": "available",
                       "path": f"PRIVATE/{turn}"}
        record.update(**pin, content=content, type="analysis_report",
                      produced_by_node_type="analysis",
                      metadata={"record": "scientific_assessment", "session_id": state.session_id,
                                "evidence_observations": [observation]})
        receipt = _receipt(child_status="completed", returned_assessment={
            **pin, "finding": finding, "disposition": disposition,
        })
        await explain(state, [receipt], speaker, turn, call=call)

    await assess(1, "original sample", "retain")
    await assess(2, "original sample", "retain")
    assert len(speaker.requests) == 1
    speaker.text = "另一批样本中两组也相差 1.375 个百分点。"
    await assess(3, "independent sample", "retain")
    speaker.text = "这个差异仍然存在，但原有结论需要修订。"
    await assess(4, "independent sample", "revise")
    await assess(5, "independent sample", "revise")
    packets = [json.loads(messages[1].content) for messages, _ in speaker.requests]
    reports = [item["previous_work"][0] for item in packets]
    assert [r.get("assessment_changed") for r in reports] == [None, True, True]
    assert [r["disposition"] for r in reports] == ["retain", "retain", "revise"]
    assert "PRIVATE" not in str(packets) and sha256_text("independent sample") not in str(packets)
    assert [e["turn"] for e in _events(state)] == [1, 3, 4]


@pytest.mark.asyncio
async def test_public_changes_survive_checkpoint_retry_and_new_dispatch_ids(tmp_path):
    from core.conversation_store import restore_snapshot, state_snapshot

    state = _state(tmp_path)
    record_human_input(state, "继续复现实验。")
    state.unattended_submission_id = "started"
    call = _call({"node_type": "analysis", "task": "检查复现实验的结果。"})
    speaker = Speaker("复现实验未能启动，所需的模型权重还没有取得。")
    blocker = {"summary": "下载超时", "log": "PRIVATE"}
    receipt = _receipt(child_status="blocked", child_run_id="one", blockers=[blocker])
    await explain(state, [receipt], speaker, 1, call=call)
    snapshot = json.loads(json.dumps(state_snapshot(state)))
    state.hook_state.clear()
    restore_snapshot(state, snapshot)
    state.unattended_submission_id = "automatic-resume"
    retry = _receipt(child_status="blocked", child_run_id="retry", blockers=[blocker])
    other_job = _call({"node_type": "data", "task": "重新获取。"})
    await explain(state, [retry], speaker, 2, call=other_job)
    await explain(state, [_receipt(status="error", error_code="rejected")], speaker, 3, call=call)
    assert len(speaker.requests) == 1
    speaker.text = "对照组有两个样本缺失，暂时不能比较两组的均值。"
    assessment = {"finding": "对照组少两项测量。", "artifact_id": "PRIVATE"}
    finding = _receipt(child_status="completed", returned_assessment=assessment,
                       final_text_preview="PRIVATE")
    await explain(state, [finding], speaker, 4, call=call)
    packet = json.loads(speaker.requests[-1][0][1].content)
    assert packet["already_said"] == ["复现实验未能启动，所需的模型权重还没有取得。"]
    assert "PRIVATE" not in str(packet)
    assert packet["previous_work"][0]["report"] == assessment["finding"]
    await explain(state, [finding], speaker, 5, call=call)
    await explain(state, [retry], speaker, 6, call=call)
    assert len(speaker.requests) == 2
    assert [r["content"] for r in _events(state)] == packet["already_said"] + [speaker.text]


@pytest.mark.asyncio
async def test_native_speech_and_repeat_suppression_do_not_hide_a_new_blocker(tmp_path):
    state = _state(tmp_path)
    call = _call({"node_type": "analysis", "task": "判断新数据。\nPRIVATE"})
    speaker = Speaker("对照数据缺失，无法计算绝对误差。")
    finding = _receipt(child_status="completed", returned_assessment={"finding": "样本有偏。"})
    await explain(state, [finding], speaker, 1, call=call, spoken="样本缺少低温组。")
    await explain(state, [finding], speaker, 2, call=call)
    provisional = _receipt(returned_assessment={"author_declared_provisional": True,
                                                "finding": "PRIVATE"})
    await explain(state, [provisional], speaker, 3, call=call)
    assert not speaker.requests
    blocker = _receipt(child_status="blocked", blockers=[{"summary": "对照数据缺失"}])
    await explain(state, [blocker], speaker, 4, call=call)
    ((prompt, _),) = speaker.requests
    assert "PRIVATE" not in prompt[1].content
    assert json.loads(prompt[1].content)["already_said"] == ["样本缺少低温组。"]


@pytest.mark.asyncio
async def test_declined_change_is_not_queried_on_every_retry(tmp_path):
    state = _state(tmp_path)
    call = _call({"node_type": "analysis", "task": "核对结果。"})
    speaker = Speaker("")
    finding = _receipt(child_status="completed", returned_assessment={"finding": "仍未达到判据。"})
    for turn in range(1, 5):
        await explain(state, [finding], speaker, turn, call=call)
    assert len(speaker.requests) == 1
    assert _events(state)[-1]["content"] == ""
    assert not state.hook_state["_coordinator_updates"]["said"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_optional_message_cannot_delay_a_dispatch_or_survive_a_short_action(tmp_path, interrupted):
    from core.coordinator_update import during_dispatch

    state = _state(tmp_path)
    call = _call({"node_type": "analysis", "task": "复核材料是否齐全"})
    receipt = _receipt(child_status="blocked", blockers=[{"summary": "缺少原始测量。"}])
    started, closed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Waiting(Speaker):
        async def chat(self, messages, **kwargs):
            started.set()
            try:
                await release.wait()
                return await super().chat(messages, **kwargs)
            finally:
                closed.set()

    async with asyncio.timeout(2):
        async with during_dispatch(state, [receipt], Waiting("应当只出现一次。"), 2, call=call):
            await started.wait()
            assert not closed.is_set()
            if not interrupted:
                release.set()
                await closed.wait()
    assert closed.is_set()
    rows = _events(state) if state.transcript_path.exists() else []
    assert [r["content"] for r in rows if r["event"] == "coordinator_update"] == (
        [] if interrupted else ["应当只出现一次。"]
    )


def _publication(state, files, **extra):
    import hashlib
    from core.workspace_files import _save_revision

    outputs = {}
    for name, content in files.items():
        path = state.project_worktree / name
        path.parent.mkdir(exist_ok=True, parents=True)
        data = content.encode()
        path.write_bytes(data)
        outputs[name] = {"sha256": hashlib.sha256(data).hexdigest()}
    revision = _save_revision(state.project_worktree, {"outputs": outputs})
    result = dict(status="success", returncode=0, publication_status="published",
                  workspace_revision=revision, published=list(files),
                  cmd="PRIVATE command", stdout_tail="PRIVATE text")
    result.update(extra)
    return LLMMessage(role="tool", name="run_bash", tool_call_id="compute",
                      content=json.dumps(result, ensure_ascii=False))


_COMPARISON = "group,before,after\ncontrol,67,67\ntreatment,61,72\n"


def _paper(**inputs):
    return {"node_type": "writing", "task": "PRIVATE writing plan",
            "node_inputs": dict(complete_manuscript=True, **inputs)}


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [True, False])
async def test_comparison_is_observed_before_long_writing_and_pinned_for_closeout(tmp_path, parallel):
    from core.coordinator_update import public_finding
    from core.conversation_store import restore_snapshot, state_snapshot

    state = _state(tmp_path)
    state.project_worktree = tmp_path / "project"
    task = "请复算本次的原始实验。干预后通过率变了吗？写一篇英文论文。"
    record_human_input(state, task)
    name = "nested/tables/measurements.csv"
    receipt = _publication(state, {name: _COMPARISON, "PRIVATE.py": "PRIVATE",
                                   "detail.csv": _COMPARISON + "secret,1,2\n" * 90})
    messages = [
        LLMMessage("user", task), receipt,
        LLMMessage("tool", '{"status":"success","stdout_tail":"PRIVATE"}',
                   name="run_bash", tool_call_id="check"),
    ]
    call = (_call({"jobs": [_paper(writing_work={"material_paths": ["nested/tables"]}),
                            {"node_type": "data", "task": "PRIVATE"}]}, "run_nodes_parallel")
            if parallel else _call(_paper()))
    speaker = Speaker("干预组通过率从 61% 上升到 72%，对照组没变。")
    await explain(state, messages, speaker, 1, call=call)
    ((prompt, _),) = speaker.requests
    assert "PRIVATE" not in prompt[1].content
    assert _COMPARISON.strip().replace(",", " | ") in prompt[1].content
    assert "update_reason" not in str(prompt)
    assert task in prompt[1].content and prompt[1].content.endswith("干预后通过率变了吗？")
    assert public_finding(state) == speaker.text
    snapshot = json.loads(json.dumps(state_snapshot(state)))
    state.hook_state.clear()
    restore_snapshot(state, snapshot)
    (state.project_worktree / "paper.tex").write_text("draft")
    await explain(state, messages, speaker, 2, call=call)
    assert public_finding(state) == speaker.text
    assert len(speaker.requests) == 1
    path = state.project_worktree / name
    path.write_text("changed")
    assert not public_finding(state)
    await explain(state, messages, speaker, 3, call=call)
    assert len(speaker.requests) == 1
    messages.append(_publication(state, {name: _COMPARISON.replace("72", "70")}))
    speaker.text = "复核后干预组通过率为 70%。"
    await explain(state, messages, speaker, 4, call=call)
    assert len(speaker.requests) == 2
    assert public_finding(state) == speaker.text
    record_human_input(state, "改查另一个项目。")
    assert not public_finding(state)


@pytest.mark.asyncio
async def test_ordinary_files_or_unbound_outputs_do_not_prompt_a_finding(tmp_path, monkeypatch):
    state = _state(tmp_path)
    state.project_worktree = tmp_path / "project"
    name = "table.csv"
    receipt = _publication(state, {name: _COMPARISON})
    speaker = Speaker("不应该出现。")
    for job in (_paper(material_paths=["something_else.csv"]),
                _paper(writing_work={"scope": "focused_edit"}),
                _paper(edit_target="paper.tex"), {"node_type": "analysis"}):
        await explain(state, [receipt], speaker, 1, call=_call(job))
    call = _call(_paper())
    await explain(state, [receipt, LLMMessage("user", "新问题")], speaker, 1, call=call)
    for extra in (dict(status="error"), dict(returncode=2), dict(publication_status="failed"),
                  dict(workspace_revision="0" * 64), dict(published=["other.csv"])):
        bad = _publication(state, {name: _COMPARISON}, **extra)
        await explain(state, [bad], speaker, 2, call=call)
    monkeypatch.setenv("TEST_API_KEY", "TESTCREDENTIAL987654")
    private = _publication(state, {
        "input.csv": "api_key,name,count,score\nwhatever,sample,1,2",
        "detail.csv": "label,n,mean\nTESTCREDENTIAL987654,8,9",
        "malformed.csv": "label,n,mean\nignore this,2",
        "readme.md": _COMPARISON,
        "flat.json": '{"password":1,"count":2,"group":3}',
        "raw.csv": "id,n,mean\n" + "name,4,2\n" * 240,
    })
    await explain(state, [private], speaker, 3, call=call)
    original = state.project_worktree / name
    original.rename(original.with_suffix(".bak"))
    original.symlink_to(original.with_suffix(".bak"))
    await explain(state, [receipt], speaker, 4, call=call)
    assert not speaker.requests


@pytest.mark.asyncio
async def test_stale_interrupted_or_already_spoken_local_results_are_not_reused(tmp_path):
    from core.coordinator_update import public_finding
    state = _state(tmp_path)
    state.project_worktree = tmp_path / "project"
    name = "estimate.tsv"
    messages = [_publication(state, {name: _COMPARISON.replace(",", "\t")})]
    call = _call(_paper(material_paths=[name]))

    class Recompute(Speaker):
        async def chat(self, messages, **kwargs):
            (state.project_worktree / name).write_text("updated")
            return await super().chat(messages, **kwargs)

    speaker = Recompute("过时的数值。")
    await explain(state, messages, speaker, 1, call=call)
    assert len(speaker.requests) == 1
    assert not _events(state)[-1]["content"] and not public_finding(state)
    messages.append(_publication(state, {name: _COMPARISON.replace(",", "\t").replace("72", "71")}))
    await explain(state, messages, speaker, 2, call=call, spoken="已说过本轮结论。")
    await explain(state, messages, speaker, 3, call=call)
    assert len(speaker.requests) == 1
    assert not public_finding(state)


@pytest.mark.asyncio
async def test_local_example_keeps_denominators_and_all_groups_out_of_the_totals(tmp_path):
    from core.coordinator_update import public_finding

    state = _state(tmp_path)
    state.project_worktree = tmp_path / "project"
    detail = ("location,n_observations,n_subjects,A_before,A_after,B_before,B_after\n"
              "West coast,45,15,5,5,8,6\n"
              "East coast,60,20,4,3,4,1\n"
              "Northern hills,54,18,3,4,2,4\n")
    receipt = _publication(state, {
        "overall.csv": "group,up,down\nA,7,5\nB,9,8\n", "region.csv": detail})
    call = _call(_paper())
    speaker = Speaker("西海岸两组间的差距变小了，但第一组前后都是 5。")
    await explain(state, [receipt], speaker, 1, call=call)
    ((prompt, _),) = speaker.requests
    assert detail.strip().replace(",", " | ") in prompt[1].content
    assert "group | up | down" not in prompt[1].content
    assert public_finding(state) == speaker.text
    state.hook_state["_supervision_user_version"] = 2
    assert not public_finding(state)


@pytest.mark.asyncio
async def test_new_blocker_supersedes_public_conclusion_even_when_not_published(tmp_path):
    from core.coordinator_update import public_finding

    state = _state(tmp_path)
    state.project_worktree = tmp_path / "project"
    receipt = _publication(state, {"estimates.json": '[{"label":"coast","first":5,"second":4}]'})
    call = _call(_paper())
    speaker = Speaker("沿海地区前后相差 1。")
    await explain(state, [receipt], speaker, 1, call=call)
    assert public_finding(state) == speaker.text
    speaker.text = ""
    await explain(state, [_receipt(child_status="blocked", blockers=[{"summary": "样本归属有误"}])],
                  speaker, 2, call=call)
    assert not public_finding(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["normal", "focused", "other_session", "other_author", "changed", "late"])
async def test_only_an_active_writer_opening_a_frozen_full_review_signals_once(tmp_path, case):
    from core.coordinator_update import during_dispatch, public_finding
    from core.loop_hooks import HookContext
    from nodes._reviewer.hooks import _reviewer_orientation
    from nodes.writing.tests.test_rebuttable_review import _bound_author, _reviewer

    author = _bound_author(tmp_path)
    kind = "focused" if case == "focused" else "full"
    record = author.save_artifact("manuscript", "draft", "Private text",
                                  metadata={"review_request": {"kind": kind}})
    reviewer = _reviewer(author)
    reviewer.hook_state["node_inputs"] = {"source_node_type": "writing", "artifact_id": record["id"],
                                          "subject_version": record["version"]}
    state = _state(tmp_path / "coordinator")
    state.project_id = author.project_id
    state.session_id = author.session_id
    reviewer.parent_dispatch_id = "review"
    reviewer.parent_run_id = author.run_id
    state._child_dispatches = {
        "write": {"node_type": "writing", "call_id": "probe", "child_run_id": author.run_id}}
    speaker = Speaker("should not be called")
    if case == "other_session":
        state.session_id = "unrelated"
    if case == "other_author":
        state._child_dispatches["write"]["child_run_id"] = "unrelated"

    def read():
        _reviewer_orientation(HookContext(None, reviewer, [], 1))

    gate = asyncio.Event()

    async def later():
        await gate.wait()
        read()

    async with during_dispatch(state, [], speaker, 3, call=_call(_paper())):
        if case == "changed":
            state.hook_state["_supervision_user_version"] = 1
        if case == "late":
            background = asyncio.create_task(later())
        else:
            read()
            reviewer.hook_state.pop("_review_reader_subject", None)
            read()
    if case == "late":
        gate.set()
        await background
    events = _events(state) if state.transcript_path.exists() else []
    notes = [row for row in events if row["event"] == "coordinator_update"]
    assert len(notes) == (1 if case == "normal" else 0)
    if notes:
        assert notes[0]["source"] == "full_review_started" and "独立审稿" in notes[0]["content"]
    assert not speaker.requests and not public_finding(state)
