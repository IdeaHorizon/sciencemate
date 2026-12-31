"""Scientific ideas should reach the planner as context, never as a task queue."""

import json

import pytest

from core import continuous_research as research
from core import research_claims
from core import research_iteration as iteration
from core.agent_loop import run_loop
from core.llm import LLMMessage
from core.loader import load_harness
from core.research_intake import record_human_input
from core.study_feedback import available_goal_digest
from nodes.analysis.tools.research_state import _update_research_state
from nodes.writing.tests.test_complete_work_owner_loop import response
from tests import test_research_followup as followup
from tests.test_continuous_question_case import ORIGINAL, Q5, setup

owner = followup.owner
project = followup.project


def show(state, messages, *, first=True):
    iteration.present(state, messages, turn=1, first=first)
    iteration.acknowledge(state, messages, turn=1)
    items = [m for m in messages if m.context_slot == iteration.SLOT]
    assert len(items) <= 1
    if items:
        assert items[0].origin == "framework"
        return items[0].content
    return ""


@pytest.mark.asyncio
async def test_new_results_surface_once_and_same_content_does_not_reprompt(owner):
    analyst = await setup(owner, extend=False)
    messages = []
    initial = show(owner, messages)
    assert research_claims.NO_SUPPORT in initial
    assert "Q4" in initial and "可选思路" in initial
    assert initial == show(owner, messages)
    assert len(messages) == 1
    # A restored session can rebuild the facts without repeating the suggestion.
    restored = []
    assert "可选思路" not in show(owner, restored)
    assert "Q4" in restored[0].content
    await _update_research_state(analyst, verdict="continue", change_reason="Plan-only edit")
    assert "可选思路" not in show(owner, restored)
    (owner.project_worktree / "offset.txt").write_text("Boundary +2 / -2")
    await _update_research_state(analyst, verdict="continue", hypotheses=[*ORIGINAL, Q5])
    text = show(owner, messages)
    assert "Q5" in text and "可选思路" in text and research_claims.NO_SUPPORT not in text
    assert len(messages) == 1
    assert len(owner.hook_state["_research_insights"]["seen"]) == 2
    owner.hook_state["autonomy_mode"] = "unattended"
    assert not show(owner, messages) and not messages


@pytest.mark.asyncio
async def test_paper_and_conflicting_result_are_separate_opportunities(owner):
    analyst = await setup(owner, extend=True)
    msgs = []
    show(owner, msgs)
    goal = available_goal_digest(owner)
    iteration.note_delivery(
        owner,
        dict(
            child_status="completed",
            current_delivery={
                "manuscript_evidence": [
                    {
                        "checks_complete": True,
                        "manuscript": {"artifact_id": "current-article", "version": 3},
                    }
                ]
            },
        ),
        goal,
    )
    after_paper = show(owner, msgs)
    assert "重新开题" in after_paper and "current-article" in after_paper
    await _update_research_state(
        analyst,
        verdict="continue",
        hypotheses=[*ORIGINAL, dict(Q5, status="refuted", note="New counterexample.")],
    )
    challenge = show(owner, msgs)
    assert research_claims.NO_SUPPORT in challenge
    assert "Q5" in challenge and "落空最令人意外" in challenge and "重新开题" not in challenge
    record_human_input(owner, "研究这次测量的误差模型")
    assert "current-article" not in show(owner, msgs)


@pytest.mark.asyncio
async def test_coordinator_sees_branch_after_real_child_return_in_same_turn(owner, monkeypatch):
    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    seen = []

    class Analyst:
        model = "scripted"
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                assert any("direction_updates" in (m.content or "") for m in messages)
                return response(
                    "update_research_state",
                    dict(
                        verdict="continue",
                        hypotheses=[dict(id="Q1", status="active")],
                        direction_updates=[
                            dict(id="D1", question="Might the apparent exception be a symmetry?")
                        ],
                        issue_updates=[
                            dict(
                                id="G1",
                                question_id="Q1",
                                question="Check the boundary.",
                                claim="Cancellation",
                                role="critical",
                            )
                        ],
                    ),
                )
            return response(text="A separate symmetry lead is worth investigating.")

    class Coordinator:
        async def chat(self, messages, **kwargs):
            seen.append([m.content for m in messages if m.context_slot == iteration.SLOT])
            if len(seen) == 1:
                return response(
                    "run_node", dict(node_type="analysis", task="Identify a new angle.")
                )
            return response(text="The boundary matters.")

    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kw: Analyst())
    result = await run_loop(
        load_harness("_orchestrator"),
        owner,
        [LLMMessage(role="user", content=followup.QUESTION)],
        Coordinator(),
    )
    assert not seen[0] and len(seen[1]) == 1
    assert "symmetry?" in seen[1][0] and "G1" in seen[1][0] and "可选思路" in seen[1][0]
    assert len(result.tool_calls) == 1
    events = [json.loads(line) for line in owner.transcript_path.read_text().splitlines()]
    assert sum(e["event"] == "research_insight_offered" for e in events) == 1


@pytest.mark.asyncio
async def test_cross_session_and_unavailable_state_never_advance_the_claim(owner, monkeypatch):
    await setup(owner, extend=False)
    owner.session_id = "other"
    record_human_input(owner, "Explore an unrelated topic")
    assert not show(owner, [])

    def unavailable(state):
        raise ValueError("Cannot read receipt")

    monkeypatch.setattr(iteration.research_issues, "scoped_versions", unavailable)
    assert "继续可独立验证" in show(owner, [])
    assert research_claims.check(owner)[1]
    assert owner.hook_state["continuous_loop"]


def test_replanning_can_follow_diagnostic_before_a_new_literature_child(owner):
    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    research.report_blocker(owner, "Failed prediction", [], "")
    stage = research.dispatch_stage(owner)
    receipt = dict(
        child_run_id="D",
        conformance="not_applicable",
        returned_artifacts=[{"artifact_id": "log"}],
        comparison={"decision_rule": "look for a boundary effect"},
    )
    result = dict(
        child_status="completed",
        child_run_id="D",
        child_node_type="derivation",
        study_comparison_result=receipt,
    )
    launch = {"replan_stage": stage}
    receipt["comparison"]["inferred_after_return"] = True
    assert not research.note_child(owner, launch, result)
    receipt["comparison"].pop("inferred_after_return")
    assert "核对原始结果" in research.note_child(owner, launch, result)
    assert not research.note_child(owner, launch, result)
    assert research.dispatch_stage(owner)["step"] == "review"


def test_unchecked_manuscript_is_not_a_milestone(owner):
    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    iteration.note_delivery(
        owner,
        dict(
            child_status="completed",
            current_delivery={
                "manuscript_evidence": [
                    {"checks_complete": False, "manuscript": {"artifact_id": "unready"}}
                ]
            },
        ),
        available_goal_digest(owner),
    )
    assert "_research_last_article" not in owner.hook_state
    assert not show(owner, [])


@pytest.mark.asyncio
async def test_rejected_approvals_return_to_research_even_if_opinion_keeps_changing(
    owner, monkeypatch
):
    from core import research_progress as progress
    from tests.test_continuous_question_case import CASE, review

    await setup(owner, extend=False)
    report, _ = await review(owner, monkeypatch, CASE, "control.txt")
    assert research_claims.NO_SUPPORT in report["article_hold"]
    for index in range(progress.BATCH_LIMIT):
        identifier = f"new-report-{index}"
        result = dict(
            status="success",
            child_status="completed",
            child_run_id=f"analysis-{index}",
            child_node_type="analysis",
            returned_assessment=dict(report, artifact_id=identifier),
            current_delivery={"artifact_ids": [identifier]},
        )
        assert "回到科研本身" in research.note_child(owner, {}, result)
        progress.note_batch(owner, [{"name": "run_node", "result": result}])
    assert progress.needs_action(owner)
    assert "立即重新调研文献" in research.followup(
        owner, status="continue", repeated=False, stalls=0, stop_key=None, busy=False
    )
    assert owner.hook_state["continuous_loop"]


@pytest.mark.asyncio
async def test_review_checks_all_pinned_sources_even_if_report_mentions_only_one(
    owner, monkeypatch
):
    from core.manuscript_evidence import before_manuscript
    from tests.test_continuous_question_case import CASE, review
    from tests.test_manuscript_evidence import PAPER

    analyst = await setup(owner, extend=True)
    await _update_research_state(
        analyst,
        verdict="continue",
        hypotheses=[*ORIGINAL, dict(Q5, evidence=["control.txt", "offset.txt"])],
        change_reason="Both arms are needed.",
    )
    await review(owner, monkeypatch, CASE, "offset.txt")
    assert before_manuscript(owner, dict(PAPER)) is None
    (owner.project_worktree / "control.txt").write_text("An additional control reversed.")
    assert before_manuscript(owner, dict(PAPER))["child_started"] is False


@pytest.mark.asyncio
async def test_current_research_view_and_gate_use_the_same_working_study(owner):
    from core.loop_hooks_builtin import current_situation_notice
    from core.research_state_reader import latest
    from tests.test_study_feedback import _run

    await setup(owner, extend=False)
    other = _run(owner, "analysis", session="other")
    other.hook_state["continuous_research_context"] = True
    await _update_research_state(
        other, verdict="continue", hypotheses=[dict(id="unrelated", status="active")]
    )
    assert latest(owner.project_worktree, state=owner)[0] == 1
    assert latest(owner.project_worktree, state=other)[0] == 2
    _, notice = current_situation_notice(owner)
    assert "Q4" in notice and "unrelated" not in notice
    assert "read_research_state(version=1)" in notice

    from core.verdict_authority import analysis_verdict_for

    assert analysis_verdict_for(owner, "Q4")["status"] == "refuted"
    assert analysis_verdict_for(owner, "unrelated") is None


def test_branch_hints_and_measurements_do_not_merge_similar_question_names(owner, monkeypatch):
    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    goal = available_goal_digest(owner)
    data = dict(goal_digest=goal, child_status="completed", owed_by="analysis")
    rows = [
        dict(data, dispatch_id="test", question_ids=["H1"]),
        dict(
            data, dispatch_id="other", comparison={"issue_ids": ["H1"], "issue_pins": {"H1": "x"}}
        ),
    ]
    monkeypatch.setattr(iteration, "study_status", lambda _: rows)
    assert not show(owner, [])
    rows.append(dict(rows[0], dispatch_id="test2"))
    assert "独立复现" in show(owner, [])
    rows.append(dict(rows[0], dispatch_id="test3"))
    assert "可选思路" not in show(owner, [])


def test_recent_comparison_surfaces_without_hypotheses_and_respects_scope(owner):
    from tests.test_result_review import measured

    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    measured(owner, dispatch="result-without-hypotheses")
    notice = show(owner, [])
    assert "检验已返回待裁决" in notice and "result-without-hypotheses" in notice
    assert followup.QUESTION in notice
    assert "事前判据" not in notice  # This diagnostic was inferred only after return.
    record_human_input(owner, "进展如何？")
    notice = show(owner, [])
    assert followup.QUESTION in notice and "进展如何" not in notice
    record_human_input(owner, "Choose a different research goal.")
    assert not show(owner, [])


@pytest.mark.asyncio
async def test_long_history_prioritizes_original_goal_main_gap_and_real_intervention(
    owner, monkeypatch
):
    from core.llm import framework_notice_body

    analyst = await setup(owner, extend=False)
    issues = [
        dict(
            id=f"G{i}",
            role="critical",
            claim="Unresolved. " * 40,
            question="Uncertain preliminary result. " * 20,
        )
        for i in range(9)
    ]
    issues[-1].update(question="What matched control could rule out reweighting?")
    result = await _update_research_state(
        analyst,
        verdict="continue",
        issue_updates=issues,
        direction_updates=[
            dict(id=f"D{i}", question="Unrelated historical idea. " * 20, reason="Reason." * 50)
            for i in range(4)
        ],
    )
    assert result["status"] == "success"
    await followup.review(owner, monkeypatch)
    # Only the rendered view is mocked. The study return above is a real unbound dispatch.
    target = dict(required_all=["Q4"], required_issues=["G8"])
    monkeypatch.setattr(iteration.research_target, "current", lambda _: target)
    monkeypatch.setattr(iteration.research_target, "brief", lambda _: "Bound claim: Q4 with G8")

    msgs = []
    body = show(owner, msgs)
    assert followup.QUESTION in body and "Bound claim: Q4" in body
    assert "matched control" in body and body.index("G8") < body.index("G0")
    assert "Q4" in body and "refuted" in body and "仅列部分" in body
    assert followup.LEAD["alternative"] in body and followup.LEAD["distinguishing_evidence"] in body
    assert len(framework_notice_body(msgs[0])) <= 3200


def test_parallel_pending_prioritizes_primary_return_time_and_excludes_other_goals(
    owner, monkeypatch
):
    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    current = dict(
        goal_digest=available_goal_digest(owner),
        child_status="completed",
        sources_current=True,
        owed_by="analysis",
    )
    rows = [
        dict(current, returned_at="b", dispatch_id="main-new", question_ids=["Q4"]),
        dict(current, returned_at="a", dispatch_id="main-old", question_ids=["Q4"]),
        dict(current, returned_at="c", dispatch_id="recent-side", question_ids=["Q1"]),
        dict(
            current,
            returned_at="d",
            dispatch_id="unrelated",
            question_ids=["Q4"],
            goal_digest="other",
        ),
    ]
    monkeypatch.setattr(iteration, "study_status", lambda _: rows)
    monkeypatch.setattr(iteration.research_target, "current", lambda _: {"required_all": ["Q4"]})
    notice = show(owner, [])
    assert '"检验已返回待裁决": "main-new"' in notice
    assert '"共待裁决": "3"' in notice and "unrelated" not in notice
    rows[0].update(owed_by=None, action="revise", assessment=dict(artifact_id="Main", version=2))
    assert '"关联意见": "Main"' in show(owner, [])
    rows[0]["sources_current"] = False
    assert '"关联意见": "Main"' not in show(owner, [])


def test_only_acknowledge_visible_cue_never_cycle_or_consume_on_eviction(owner, monkeypatch):
    from core.research_insight import Lead

    owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    leads = dict(change=Lead("first", "First cue"), line=Lead("second", "Second cue"))
    monkeypatch.setattr(iteration, "snapshot", lambda *_: (["Evidence"], leads))
    msgs = []
    iteration.present(owner, msgs, turn=1, first=True)
    assert "First cue" in msgs[0].content
    iteration.acknowledge(owner, [], turn=1)  # The request projection evicted this notice.
    assert "_research_insights" not in owner.hook_state
    assert "First cue" in show(owner, [], first=False)
    assert owner.hook_state["_research_insights"]["seen"] == ["first"]
    assert "可选思路" not in show(owner, [])
    leads.pop("change")
    assert "Second cue" in show(owner, [])
    assert owner.hook_state["_research_insights"]["seen"] == ["first", "second"]


@pytest.mark.asyncio
async def test_void_turn_replays_cue_then_acknowledges_success_once(owner, monkeypatch):
    from core import agent_loop
    from core.llm import LLMResponse

    await setup(owner, extend=False)
    monkeypatch.setattr(agent_loop, "_VOID_RETRY_DELAYS", (0,))
    notices = []

    class Retry:
        async def chat(self, messages, **kwargs):
            (notice,) = [m.content for m in messages if m.context_slot == iteration.SLOT]
            notices.append(notice)
            assert "_research_insights" not in owner.hook_state
            if len(notices) == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[],
                    usage={"completion_tokens": 1},
                    finish_reason="stop",
                    protocol_leak=True,
                    leak_kind="empty",
                )
            return response(text="The control is informative.")

    await run_loop(
        load_harness("_orchestrator"),
        owner,
        [LLMMessage(role="user", content=followup.QUESTION)],
        Retry(),
    )
    assert len(notices) == 2 and notices[0] == notices[1] and "可选思路" in notices[0]
    assert len(owner.hook_state["_research_insights"]["seen"]) == 1


@pytest.mark.asyncio
async def test_read_only_change_clears_slot_even_with_same_revision(owner):
    from core.side_effect_contract import declare_read_only

    await setup(owner, extend=False)
    msgs = []
    assert "Q4" in show(owner, msgs)
    declare_read_only(owner, "Review only.")
    assert not show(owner, msgs, first=False)
    assert not msgs


@pytest.mark.asyncio
async def test_later_host_hold_suppresses_stale_recommendation(owner, monkeypatch):
    from tests.test_continuous_question_case import CASE, review

    await setup(owner, extend=True)
    report, _ = await review(owner, monkeypatch, CASE, "offset.txt")
    assert report["direction_choice"]["action"] == "continue"
    iteration.note_delivery(
        owner,
        dict(
            child_status="completed", returned_assessment=dict(report, article_hold="Missing Q2.")
        ),
        available_goal_digest(owner),
    )
    notice = show(owner, [])
    assert "Missing Q2." in notice and '"取舍": "continue"' not in notice
