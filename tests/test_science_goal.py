"""One scientific path for all sessions, including those with saved pre-upgrade controls."""
from __future__ import annotations

import io
import json
from unittest.mock import AsyncMock

import pytest

from core import pause, pause_driver
from core.llm import LLMResponse
from core.science_goal import ScienceGoal
from core.state import State
from platform_runtime import serve_jsonl
from tests.test_platform_runtime import _FakeLLM, _write_instruction_files

pytestmark = pytest.mark.asyncio
BRIEF = "检验两种计分规则下的排名反转能否复现，目标为完整论文。"


def policy(revision=1, **values):
    return dict({"goal_id": "goal-a", "enabled": True, "revision": revision, "ended": False,
                 "amendments": [], "allow_intake": True, "allow_continuation": True}, **values)


def reply(content):
    if isinstance(content, LLMResponse):
        return content
    return LLMResponse(content=json.dumps(content, ensure_ascii=False)
                       if isinstance(content, dict) else content, tool_calls=[],
                       finish_reason="stop", usage={"total_tokens": 3})


def save_legacy(path, session_id="sid", **fields):
    path.parent.mkdir(exist_ok=True, parents=True)
    data = dict(goal_id="goal-a", revision=1, session_id=session_id,
                status="ready", reason="", goal=BRIEF, amendments=[],
                history=[{"plan": "old private draft"}], round=1, intake_ref={"index": -1})
    data.update(fields)
    path.write_text(json.dumps(data))
    return data


def legacy_worker(state, directory):
    save_legacy(directory / "science_goal.json", state.session_id, research_deadline=state.research_deadline)
    state.science_goal = ScienceGoal(state, directory)
    return state.science_goal


def turn(control, **kwargs):
    return dict({"op": "run_unattended", "request_id": "task", "message": BRIEF,
                 "autonomy_mode": "autonomous", "authorized_risk_classes": [],
                 "science_goal": control, "max_turns": 8}, **kwargs)


async def session(tmp_path, responses, *ops):
    home = tmp_path / "home"
    _write_instruction_files(home, "proj")
    requests = [
        dict(op="init", request_id="init", tenant_id="test", project_id="proj",
             session_id="sid", home_dir=str(home)),
        *ops, dict(op="terminate", request_id="end"),
    ]
    llm = _FakeLLM([reply(r) for r in responses])
    events = []
    try:
        await serve_jsonl(io.StringIO("".join(json.dumps(r) + "\n" for r in requests)),
                          lambda kind, **p: events.append(dict(p, type=kind)), llm=llm)
    finally:
        pause.clear_all()
        pause_driver.set_auto_approve(False)
    assert not [e for e in events if e["type"] == "error"]
    assert events[0]["supports_science_goal"]
    results = [e["data"] for e in events if e["type"] == "result"]
    assert len(results) == len(ops)
    path = home / "projects/proj/sessions/sid/runs/science_goal.json"
    return llm, results, json.loads(path.read_text()) if path.exists() else None


@pytest.mark.parametrize("mode", ["assisted", "autonomous", "unattended"])
@pytest.mark.parametrize("text", [BRIEF, "只改一张图", "这项研究有进展吗？", "你好"])
@pytest.mark.parametrize("enabled", [None, True, False])
async def test_single_normal_path_for_every_request(tmp_path, mode, text, enabled):
    op = turn(None if enabled is None else policy(enabled=enabled), message=text, autonomy_mode=mode)
    llm, [result], saved = await session(tmp_path, ["收到。"], op)
    assert saved is None and len(llm.seen) == 1
    assert result["status"] == "completed" and result["unattended_turns"] == 1
    assert result["final_text"] == "收到。"
    assert "science_goal" not in result


async def test_no_model_can_certify_an_old_goal_by_claiming_ready(tmp_path):
    path = tmp_path / "home/projects/proj/sessions/sid/runs/science_goal.json"
    before = save_legacy(path)
    llm, [result], after = await session(tmp_path, ['{"decision":"ready","manuscript_id":"old"}'], turn(policy()))
    assert len(llm.seen) == 1 and after["history"] == before["history"]
    assert after["status"] == "blocked" and result["status"] == "incomplete"


@pytest.mark.parametrize("pause_first", [False, True])
async def test_approval_answer_rejoins_goal_and_never_creates_an_extra_human_reply(
    tmp_path, pause_first
):
    call = {"id": "a1", "type": "function", "function": {
        "name": "request_human_input",
        "arguments": json.dumps({"question": "使用哪个数据集？",
                                 "options": ["已有数据", "授权新数据"],
                                 "recommended_option_index": 0}),
    }}
    ask = LLMResponse(content=None, tool_calls=[call], finish_reason="tool_calls", usage={})
    save_legacy(tmp_path / "home/projects/proj/sessions/sid/runs/science_goal.json")
    before_answer = []
    if pause_first:
        before_answer.append(dict(
            op="answer", request_id="stale", pause_id="a1", answer="", review_pending=True,
            science_goal=policy(2, enabled=False), autonomy_mode="autonomous",
            authorized_risk_classes=[],
        ))
    _, results, record = await session(tmp_path, [
        ask, "已有对照不足。",
    ], turn(policy(), autonomy_mode="assisted"), *before_answer,
        dict(op="answer", request_id="answer", pause_id="a1", answer="已有数据",
             science_goal=policy(3 if pause_first else 1), autonomy_mode="assisted",
             authorized_risk_classes=[]))
    first, last = results[0], results[-1]
    if pause_first:
        assert results[1]["pause_id"] == "a1" and results[1]["dialogue_only"]
        assert "已暂停" in results[1]["final_text"]
    assert first["status"] == "paused" and first["pause_id"] == "a1"
    assert last["status"] == "incomplete" and last["unattended_turns"] == 1
    assert record["round"] == 1 and record["goal"] == BRIEF


async def test_switch_off_does_not_strand_a_live_chat_question(tmp_path):
    call = {"id": "a1", "type": "function", "function": {
        "name": "request_human_input",
        "arguments": json.dumps({"question": "使用哪个数据集？", "options": ["已有数据", "新数据"],
                                 "recommended_option_index": 0}),
    }}
    ask = LLMResponse(content=None, tool_calls=[call], finish_reason="tool_calls", usage={})
    save_legacy(tmp_path / "home/projects/proj/sessions/sid/runs/science_goal.json")
    _, [first, last], saved = await session(
        tmp_path, [ask, "按用户选择使用已有数据。"], turn(policy(), autonomy_mode="assisted"),
        dict(op="answer", request_id="answered", pause_id="a1", answer="已有数据",
             science_goal=policy(2, enabled=False, switch_off=True),
             autonomy_mode="assisted", authorized_risk_classes=[]),
    )
    assert first["status"] == "paused"
    assert last["status"] == "completed" and "已有数据" in last["final_text"]
    assert saved["goal"] == BRIEF and saved["status"] == "paused"


async def test_settings_sync_preserves_goal_without_claiming_a_worker(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    goal = legacy_worker(state, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    original = goal.data["goal"]
    goal.declare(policy(2, enabled=False))
    reopened = ScienceGoal(state, tmp_path)
    reopened.declare(policy(3))
    assert reopened.data["status"] == "ready" and reopened.data["goal"] == original
    reopened.begin(policy(2), "run_unattended")
    assert not reopened.engaged and reopened.data["status"] == "ready"
    reopened.begin(policy(3), "run_unattended")
    assert reopened.engaged and reopened.data["status"] == "running"
    assert reopened.data["goal"] == original


async def test_authorized_resumption_only_once_and_cannot_extend_deadline(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    state.research_deadline = {"closeout_at": "2090-01-01T12:00:00Z"}
    goal = legacy_worker(state, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    goal.declare(policy(2, enabled=False))
    with pytest.raises(ValueError):
        goal.begin(policy(resume=True), "run_unattended", True)
    state.research_deadline = {"closeout_at": "2100-01-01T12:00:00Z"}
    updated = policy(3, resume=True)
    goal.declare(updated)
    goal.begin(updated, "run_unattended", True)
    assert state.research_deadline["closeout_at"].startswith("2090")
    with pytest.raises(ValueError):
        goal.begin(updated, "run_unattended", True)


async def test_constraints_invalidate_inflight_calls_without_an_editor(tmp_path):
    from core.study_feedback import available_goal_digest
    from core.tool_registry import execute

    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    goal = legacy_worker(state, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    state.hook_state["_routed_science_revision"] = goal.context_version
    original = available_goal_digest(state)
    goal.note_input("不再追加实验")
    assert original and available_goal_digest(state) != original
    assert "不再追加实验" in goal.guidance() and "old private draft" not in goal.guidance()
    denied = await execute("run_node", state, node_type="experiment", node_inputs={"task": "run"})
    assert denied["error_code"] == "science_goal_amended" and not denied["executed"]
    goal.declare(policy(2, enabled=False))
    assert not available_goal_digest(state)
    denied = await execute("run_node", state, node_type="experiment", node_inputs={"task": "run"})
    assert denied["error_code"] == "science_goal_paused" and not denied["executed"]


async def test_limit_does_not_claim_publication_or_replenish_the_budget(tmp_path):
    save_legacy(tmp_path / "home/projects/proj/sessions/sid/runs/science_goal.json")
    llm, [result], saved = await session(
        tmp_path, ["第一轮结束"], turn(policy(), max_turns=1))
    assert saved["status"] == "blocked" and result["status"] == "incomplete"
    assert len(llm.seen) == 1 and "上限" in result["final_text"]


@pytest.mark.parametrize("status", ["blocked", "paused"])
async def test_main_chat_continues_without_new_intake_or_switch_revision(tmp_path, status):
    path = tmp_path / "home/projects/proj/sessions/sid/runs/science_goal.json"
    before = save_legacy(path, status=status)
    ctl = policy(continue_previous=True, allow_intake=False)
    _, [result], saved = await session(tmp_path, ["核对完成"], turn(
        ctl, request_id="manual", message="继续上次任务，先核对已有成果和已提交作业。",
    ))
    assert result["status"] == "incomplete"
    assert saved["round"] == 1 and saved["history"] == before["history"]
    assert saved["revision"] == before["revision"]
    assert saved["goal"] == BRIEF and saved["intake_ref"] == before["intake_ref"]
    assert saved.get("followups", []) == before.get("followups", [])
    assert not (tmp_path / "home/projects/proj/research_intake.json").exists()


async def test_main_stop_keeps_the_switch_and_never_grants_a_background_resume(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    goal = legacy_worker(state, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    goal.stop_turn()
    assert goal.enabled and goal.halted and goal.status()["status"] == "paused"
    goal.begin(policy(allow_intake=False), "run_unattended", system=True)
    assert not goal.running
    ctl = policy(continue_previous=True, allow_intake=False)
    with pytest.raises(ValueError):
        goal.begin(ctl, "run_unattended", system=True)
    for _ in range(2):
        goal.begin(ctl, "run_unattended")
        assert goal.running
        goal.stop_turn()
    goal.declare(policy(2, enabled=False))
    with pytest.raises(ValueError):
        goal.begin(ctl, "run_unattended")


@pytest.mark.parametrize("http_status,expected", [(503, "running"), (401, "blocked")])
async def test_model_outage_uses_chat_retry_policy_without_blocking_the_goal(
    tmp_path, http_status, expected,
):
    home = tmp_path / "home"
    _write_instruction_files(home, "proj")
    requests = [
        dict(op="init", request_id="init", tenant_id="test", project_id="proj",
             session_id="sid", home_dir=str(home)),
        turn(policy(), autonomy_mode="unattended"),
        dict(op="terminate", request_id="end"),
    ]

    class ProviderError(Exception):
        status = http_status

    llm = _FakeLLM([])
    save_legacy(home / "projects/proj/sessions/sid/runs/science_goal.json", status="running")
    llm.chat = AsyncMock(side_effect=ProviderError("Model unavailable"))
    events = []
    await serve_jsonl(io.StringIO("".join(json.dumps(r) + "\n" for r in requests)),
                      lambda kind, **p: events.append(dict(p, type=kind)), llm=llm)
    error, = [event for event in events if event["type"] == "error"]
    assert (error["code"] == "upstream_unavailable") == (http_status == 503)
    saved = json.loads((home / "projects/proj/sessions/sid/runs/science_goal.json").read_text())
    assert saved["status"] == expected and saved["goal"] == BRIEF
    if http_status == 503:
        continuation = turn(policy(allow_intake=False), message="核对已提交作业后接续",
                            request_id="retry", system_continuation=True)
        _, [result], after = await session(tmp_path, ["已有结果"], continuation)
        assert result["status"] == "incomplete"
        assert after["goal"] == BRIEF and after["round"] == 1
