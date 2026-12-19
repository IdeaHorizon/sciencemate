"""The science goal runs on real session turns. Only model/provider calls are scripted."""
from __future__ import annotations

import io
import json
from unittest.mock import AsyncMock

import pytest

from core import pause, pause_driver, science_goal
from core.llm import LLMResponse
from core.science_goal import ScienceGoal
from core.state import State
from platform_runtime import serve_jsonl
from tests.test_platform_runtime import _FakeLLM, _write_instruction_files

pytestmark = pytest.mark.asyncio
BRIEF = "检验两种计分规则下的排名反转能否复现，目标为完整论文。"
START = dict(intent="research", proposal="检验排名反转", plan="固定输入，比较两种计分规则",
             next_step="复算已有表格", reason="尚未排除输入差异", gaps=["缺少对照"])
CHECKS = dict(novelty="有文献对照", validity="已复算", counterevidence="已限定范围",
              reproducibility="独立重建", review_response="已逐条回应")
READY = dict(decision="ready", reason="证据支持收尾", evidence="整稿与复核记录",
             gaps=[], checks=CHECKS, manuscript_id="article")
END = dict(decision="blocked", reason="缺少独立样本", evidence="复算表", gaps=["样本不足"])


def policy(revision=1, **values):
    return dict({"goal_id": "goal-a", "enabled": True, "revision": revision, "ended": False,
                 "amendments": [], "allow_intake": True, "allow_continuation": True}, **values)


def reply(content):
    if isinstance(content, LLMResponse):
        return content
    return LLMResponse(content=json.dumps(content, ensure_ascii=False)
                       if isinstance(content, dict) else content, tool_calls=[],
                       finish_reason="stop", usage={"total_tokens": 3})


def evidence(key, ready=False):
    return dict(ready=ready, gaps=[] if ready else ["缺少整稿"], fingerprint=key,
                binding=key, summary="复算表 " + key, review_id="review" if ready else "",
                manuscript_id="article" if ready else "", plan={})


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
async def test_real_turns_update_proposal_and_plan_separately(tmp_path, monkeypatch, mode):
    snapshots = [evidence("a"), evidence("b"), evidence("c"), evidence("d", True),
                 evidence("d", True)]
    monkeypatch.setattr(science_goal, "_collect", lambda *_: snapshots.pop(0))
    llm, [result], record = await session(tmp_path, [
        START, "初步结果不稳定。",
        dict(decision="revise_plan", plan="按输入配对复算", next_step="补做配对比较",
             evidence="复算表 b", reason="目前输入有偏差"),
        "同组结果也有差异。",
        dict(decision="revise_proposal", proposal="检验零值对排名反转的影响", plan="分层验证",
             next_step="按分层判据完成独审", evidence="复算表 c", reason="只在零值组反转"),
        "已完成分层验证与独审。", READY,
    ], turn(policy(), autonomy_mode=mode))
    assert result["unattended_turns"] == 3 and result["tokens_used_delta"] == 21
    assert result["status"] == "completed" and "未对外投稿" in result["final_text"]
    assert result["final_text"].count("**科学增强**") == 1
    assert record["goal"] == BRIEF and record["status"] == "completed"
    assert [(h["proposal_version"], h["plan_version"]) for h in record["history"]] == [
        (1, 1), (1, 2), (2, 3), (2, 3),
    ]
    assert record["history"][-1]["review_id"] == "review"
    assert record["history"][-1]["checks"] == CHECKS
    for index in [0, 2, 4, 6]:
        assert llm.seen[index][1]["tools"] is None
    seen = llm.seen[5][0]
    assert any("分层验证" in (m.content or "") for m in seen)
    def callers(messages):
        return [m.content for m in messages if m.role == "user" and m.origin == "caller"]

    assert BRIEF in callers(seen)
    assert callers(seen) == callers(llm.seen[1][0])


@pytest.mark.parametrize("check", [{"intent": "task"}, "not json", {"intent": "research"}])
async def test_armed_short_or_ambiguous_task_never_becomes_research(tmp_path, check):
    llm, [result], record = await session(
        tmp_path, [check, "sum(range(11))"], turn(policy(), message="写一行求和代码"),
    )
    assert result["unattended_turns"] == 1 and record["status"] == "ready"
    assert not record["goal"] and not record["history"] and len(llm.seen) == 2


@pytest.mark.parametrize("control", [policy(enabled=False), policy(allow_intake=False), None])
async def test_off_or_previously_queued_input_never_arms_research(tmp_path, control):
    llm, _, record = await session(tmp_path, ["ok"], turn(control))
    assert len(llm.seen) == 1 and not (record or {}).get("goal")


async def test_stalled_route_requires_independent_rereview_and_stops(tmp_path):
    unchanged = dict(decision="execute", evidence="没有更多样本", reason="缺少样本",
                     next_step="尝试其他路径")
    llm, [result], record = await session(tmp_path, [
        START, "尚无新证据", unchanged, "仍无新证据", unchanged,
    ], turn(policy()))
    assert result["status"] == "incomplete" and result["unattended_turns"] == 2
    assert record["status"] == "blocked" and record["round"] == 2
    assert json.loads(llm.seen[-1][0][1].content)["route_review"] is True
    assert "复核" in result["final_text"]


async def test_new_route_gets_one_test_and_cannot_buy_unlimited_retries(tmp_path):
    def propose(n):
        return dict(decision="revise_plan", plan=f"新方案 {n}", evidence="样本仍不足",
                    reason="调整对照", next_step="检查新路径")

    _, [result], record = await session(tmp_path, [
        START, "a", propose(1), "b", propose(2), "c", propose(3),
    ], turn(policy()))
    assert result["status"] == "incomplete" and record["stalls"] == 3
    assert result["unattended_turns"] == 3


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
    before_answer = []
    if pause_first:
        before_answer.append(dict(
            op="answer", request_id="stale", pause_id="a1", answer="", review_pending=True,
            science_goal=policy(2, enabled=False), autonomy_mode="autonomous",
            authorized_risk_classes=[],
        ))
    _, results, record = await session(tmp_path, [
        START, ask, "已有对照不足。",
        dict(decision="revise_plan", plan="改用内部样本", evidence="没有外部授权",
             reason="需换路", next_step="核对内部对照"), "已核对现有数据。", END,
    ], turn(policy(), autonomy_mode="assisted"), *before_answer,
        dict(op="answer", request_id="answer", pause_id="a1", answer="已有数据",
             science_goal=policy(3 if pause_first else 1), autonomy_mode="assisted",
             authorized_risk_classes=[]))
    first, last = results[0], results[-1]
    if pause_first:
        assert results[1]["pause_id"] == "a1" and results[1]["dialogue_only"]
        assert "已暂停" in results[1]["final_text"]
    assert first["status"] == "paused" and first["pause_id"] == "a1"
    assert last["status"] == "incomplete" and last["unattended_turns"] == 2
    assert record["plan_version"] == 2 and record["goal"] == BRIEF


async def test_switch_off_does_not_strand_a_live_chat_question(tmp_path):
    call = {"id": "a1", "type": "function", "function": {
        "name": "request_human_input",
        "arguments": json.dumps({"question": "使用哪个数据集？", "options": ["已有数据", "新数据"],
                                 "recommended_option_index": 0}),
    }}
    ask = LLMResponse(content=None, tool_calls=[call], finish_reason="tool_calls", usage={})
    _, [first, last], saved = await session(
        tmp_path, [START, ask, "按用户选择使用已有数据。"], turn(policy(), autonomy_mode="assisted"),
        dict(op="answer", request_id="answered", pause_id="a1", answer="已有数据",
             science_goal=policy(2, enabled=False, switch_off=True),
             autonomy_mode="assisted", authorized_risk_classes=[]),
    )
    assert first["status"] == "paused"
    assert last["status"] == "completed" and "已有数据" in last["final_text"]
    assert saved["goal"] == BRIEF and saved["status"] == "paused"


@pytest.mark.parametrize("case", ["fresh", "missing_review", "changed", "no_checks", "error"])
async def test_model_cannot_certify_itself(tmp_path, monkeypatch, case):
    old = evidence("b", True)
    latest = old.copy()
    decision = dict(READY)
    if case == "fresh":
        old = latest = evidence("b")
    if case == "changed":
        latest["binding"] = "other"
    if case == "missing_review":
        old["review_id"] = ""
    if case == "no_checks":
        decision["checks"] = {}
    if case == "error":
        decision = "bad review"
    snapshots = [evidence("a"), old, latest, latest]
    monkeypatch.setattr(science_goal, "_collect", lambda *_: snapshots.pop(0))
    _, [result], record = await session(
        tmp_path, [START, "论文已完成", decision, "仍有缺口", END], turn(policy()),
    )
    assert result["status"] == "incomplete" and record["status"] == "blocked"


async def test_pause_during_review_never_commits_stale_work_and_restarts_from_disk(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    llm = _FakeLLM([reply(START)])
    goal = ScienceGoal(state, llm, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    await goal.prepare(BRIEF)

    async def pause_midway(*args, **kwargs):
        goal.declare(policy(2, enabled=False))
        return reply(READY)

    llm.chat = AsyncMock(side_effect=pause_midway)
    assert (await goal.next_action("ok")).kind == "stop"
    assert goal.halted and goal.data["round"] == 0 and goal.data["status"] == "paused"
    reopened = ScienceGoal(state, llm, tmp_path)
    assert not reopened.declare(policy())
    assert not reopened.running
    edits = [dict(text="只用项目数据", at="2026-12-13T10:00:00Z")]
    reopened.declare(policy(3, enabled=False, amendments=edits))
    assert reopened.data["status"] == "paused" and not reopened.running
    resume = policy(4, amendments=edits, resume=True)
    reopened.declare(resume)
    reopened.begin(resume, "run_unattended", system=True)
    assert reopened.running and "只用项目数据" in reopened.guidance()
    assert "按原委托完整介绍现稿" in reopened.guidance()
    reopened.declare(policy(5, enabled=False, ended=True))
    assert reopened.halted and not reopened.declare(resume)
    reopened.declare(policy(6, goal_id="new"))
    assert not reopened.data["goal"] and reopened.data["status"] == "ready"
    assert (tmp_path / "science_goal.5.json").is_file()


async def test_fresh_worker_resumes_from_checkpoint_without_new_human_intake(tmp_path):
    _, [result], before = await session(tmp_path, [START, "已有结果", END], turn(policy()))
    assert before["status"] == "blocked" and result["status"] == "incomplete"
    edits = [dict(text="先复算表格，限用已有数据", at="2026-12-13T10:00:00Z")]
    resumed = turn(policy(2, resume=True, amendments=edits, allow_intake=False),
                   request_id="resume", message="恢复系统续办", system_continuation=True)
    llm, [last], saved = await session(tmp_path, ["复算完成", END], resumed)
    assert saved["intake_ref"] == before["intake_ref"]
    assert saved["round"] == 2 and saved["history"][:2] == before["history"]
    assert last["unattended_turns"] == 1 and last["status"] == "incomplete"
    assert any("先复算表格" in (m.content or "") for m in llm.seen[0][0])
    assert not any(m.content == "恢复系统续办" and m.origin == "caller" for m in llm.seen[0][0])
    assert json.loads(llm.seen[1][0][1].content)["amendments"] == edits


async def test_unrelated_paper_cannot_end_a_new_goal(tmp_path, monkeypatch):
    monkeypatch.setattr(science_goal, "_collect", lambda *_: evidence("old", True))
    _, [result], saved = await session(tmp_path, [
        START, "已有旧稿", READY, "没有当前论文", END,
    ], turn(policy()))
    assert saved["status"] == "blocked" and not saved["manuscript_id"]
    assert result["status"] == "incomplete" and result["unattended_turns"] == 2


async def test_authorized_resumption_only_once_and_cannot_extend_deadline(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    state.research_deadline = {"closeout_at": "2090-01-01T12:00:00Z"}
    goal = ScienceGoal(state, _FakeLLM([reply(START)]), tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    await goal.prepare(BRIEF)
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


async def test_followup_during_review_invalidates_old_decision_and_preserves_user_limit(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    llm = _FakeLLM([reply(START)])
    goal = ScienceGoal(state, llm, tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    await goal.prepare(BRIEF)
    instruction = "先停下，只改图，不再追加实验"

    async def interrupt(*args, **kwargs):
        goal.note_input(instruction)
        return reply(END)

    llm.chat = AsyncMock(side_effect=interrupt)
    assert (await goal.next_action("旧报告")).kind == "prompt"
    assert goal.data["round"] == 0 and instruction in goal.guidance()
    llm.chat = AsyncMock(return_value=reply(dict(decision="pause", reason=instruction)))
    assert (await goal.next_action("图已改好")).kind == "stop"
    assert goal.data["status"] == "paused" and not goal.running


async def test_limit_does_not_claim_publication_or_replenish_the_budget(tmp_path):
    llm, [result], saved = await session(
        tmp_path, [START, "第一轮结束"], turn(policy(), max_turns=1))
    assert saved["status"] == "blocked" and result["status"] == "incomplete"
    assert len(llm.seen) == 2 and "上限" in result["final_text"]


@pytest.mark.parametrize("status", ["blocked", "paused"])
async def test_main_chat_continues_without_new_intake_or_switch_revision(tmp_path, status):
    _, _, before = await session(tmp_path, [START, "已有结果", END], turn(policy()))
    path = tmp_path / "home/projects/proj/sessions/sid/runs/science_goal.json"
    path.write_text(json.dumps({**before, "status": status}))
    ctl = policy(continue_previous=True, allow_intake=False)
    _, [result], saved = await session(tmp_path, ["核对完成", END], turn(
        ctl, request_id="manual", message="继续上次任务，先核对已有成果和已提交作业。",
    ))
    assert result["status"] == "incomplete"
    assert saved["round"] == 2 and saved["history"][:2] == before["history"]
    assert saved["revision"] == before["revision"]
    assert saved["goal"] == BRIEF and saved["intake_ref"] == before["intake_ref"]
    assert saved.get("followups", []) == before.get("followups", [])


async def test_main_stop_keeps_the_switch_and_never_grants_a_background_resume(tmp_path):
    state = State.new("_orchestrator", tmp_path / "runs", session_id="s")
    goal = ScienceGoal(state, _FakeLLM([reply(START)]), tmp_path)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    await goal.prepare(BRIEF)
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
    llm.chat = AsyncMock(side_effect=[reply(START), ProviderError("Model unavailable")])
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
        _, [result], after = await session(tmp_path, ["已有结果", END], continuation)
        assert result["status"] == "incomplete"
        assert after["goal"] == BRIEF and after["round"] == 1
