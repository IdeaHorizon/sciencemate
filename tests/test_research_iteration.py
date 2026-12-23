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
