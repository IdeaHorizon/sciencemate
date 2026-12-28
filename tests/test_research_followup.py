"""Only a live scientific choice can interrupt an ordinary finish."""
import json

import pytest

from core import research_followup as followup, result_review, study_feedback
from core.agent_loop import run_loop
from core.coordinator_turn import completed
from core.llm import LLMMessage
from core.loader import load_harness
from core.research_intake import record_human_input
from nodes.writing.tests.test_complete_work_owner_loop import response
from shared.lib.study_comparison import bind_comparison
from shared.tools.run_node import _finish_child
from tests import test_planned_task_proposals
from tests.test_result_review import commission_assessment, measured
from tests.test_study_feedback import _run

project = test_planned_task_proposals.project
QUESTION = "Investigate whether the reversal is genuine."
LEAD = dict(action="investigate", selected_course="Check calibration.",
            alternative="Collect more samples.", rationale="Condition and calibration coincide.",
            distinguishing_evidence="Cross both calibrations on the same raw samples.")


@pytest.fixture
def owner(project):
    state, _ = project
    state.session_id = "study"
    record_human_input(state, QUESTION)
    state.hook_state["_callable_nodes"] = ["analysis", "experiment"]
    return state


async def review(owner, monkeypatch):
    measured(owner)

    class Analyst:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response("report_scientific_assessment", {
                    "assessment": "Effect not identified.", "direction_choice": LEAD,
                    "disposition": "revise", "basis": "existing_evidence",
                    "study_dispatch_id": "first", "artifact_ids": ["clean_results__first"]})
            return response(text="Revise the claim.")

    # Stop at the real tool result so each test can exercise its own pending choice.
    receipt, messages = await commission_assessment(owner, monkeypatch, Analyst(), yield_after_return=True)
    assert LEAD["distinguishing_evidence"] in receipt["research_followup"]
    return messages


@pytest.mark.asyncio
@pytest.mark.parametrize("decline", [False, True])
async def test_unspent_investigation_one_chance_to_act_or_explain(owner, monkeypatch, decline):
    messages = await review(owner, monkeypatch)
    entry, = owner.hook_state["_research_followup"]["pending"].values()

    class Coordinator:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            assert self.calls <= 3
            if self.calls == 2:
                assert any(entry["child_run_id"] in (m.content or "") and "resolve_research" in (m.content or "")
                           for m in messages)
                if decline:
                    return response("runtime_control", {
                        "action": "resolve_research", "child_run_id": entry["child_run_id"],
                        "reasoning": "No raw readings survive. Withdraw the mechanism claim."})
            return response(text="Only the observed reversal is supported.")

    model = Coordinator()
    result = await run_loop(load_harness("_orchestrator"), owner, messages, model)
    assert result.status == ("completed" if decline else "incomplete")
    assert completed(owner) is decline
    assert model.calls == (3 if decline else 2)
    assert bool(owner.hook_state.get("_unattended_stop")) is not decline
    events = [json.loads(line) for line in owner.transcript_path.read_text().splitlines()]
    assert sum(r.get("reason") == "research_followup" for r in events if r["event"] == "turn_transition") == 1


@pytest.mark.asyncio
async def test_returned_probe_settles_action_but_owes_new_interpretation(owner, monkeypatch):
    await review(owner, monkeypatch)
    entry, = owner.hook_state["_research_followup"]["pending"].values()
    source = entry["source"]
    assert followup.before_finish(owner)
    comparison = bind_comparison(owner, dict(source=source, decision_rule="Check for a sign flip.",
                                              scope_limit="Calibration only."))
    study_feedback.reserve_dispatch(owner, {"node_type": "experiment"}, "check", diagnostic=comparison)
    child = _run(owner, "experiment")
    child.save_artifact("clean_results", "matched", "Calibrating both arms removes the difference.")
    summary = {"run_id": child.run_id, "node_type": "experiment", "status": "completed",
               "artifacts": child.list_artifacts(own_only=True)}
    result = _finish_child(owner, "experiment", {"study_comparison": comparison}, summary,
                           load_harness("experiment"), None, dispatch_id="check")
    assert result["study_comparison_result"]["comparison"]["source"] == source
    assert followup.before_finish(owner) is None
    assert not owner.hook_state["_research_followup"].get("offered")
    assert [r["dispatch_id"] for r in result_review._assignment(owner)] == ["check"]
    events = [json.loads(line) for line in owner.transcript_path.read_text().splitlines()]
    assert [r["comparison_dispatch"] for r in events if r["event"] == "research_choice_addressed"] == ["check"]


@pytest.mark.asyncio
async def test_wrong_version_and_stale_advice_cannot_settle_or_reopen_work(owner, monkeypatch):
    await review(owner, monkeypatch)
    entry, = owner.hook_state["_research_followup"]["pending"].values()
    source = entry["source"]
    for pin, status, check in [(dict(source, content_hash="changed"), "completed", "not_applicable"),
                               (source, "blocked", "missing"), (source, "completed", "missing")]:
        followup.note_comparison(owner, {"study_comparison_result": {
            "comparison": {"source": pin}, "returned_artifacts": [source], "child_status": status,
            "conformance": check, "dispatch_id": "wrong"}})
    assert followup.resolve(owner, "other", "Ignore this.")["status"] == "error"
    assert followup.resolve(owner, entry["child_run_id"], " ")["status"] == "error"
    assert followup.before_finish(owner)
    record_human_input(owner, "Only list current files.")
    assert followup.before_finish(owner) is None
    assert followup.resolve(owner, entry["child_run_id"], "Old.")["status"] == "error"


def test_full_review_gap_is_scoped_and_repaired_in_place(owner, monkeypatch):
    monkeypatch.setattr("core.science_evidence.collect_science_evidence",
                        lambda *args, **kw: {"ready": kw["expected"] == paper["manuscript"]})
    pin = dict(artifact_id="paper", version=1, content_hash="v1")
    paper = dict(manuscript=pin, checks_complete=False, gaps=["Missing control"])
    result = dict(child_run_id="author", current_delivery={"manuscript_evidence": [paper]})
    request = {"writing_work": {"final_review_scope": "full"}}
    assert not followup.consider(owner, result, {"complete_manuscript": True})
    assert "Missing control" in followup.consider(owner, result, request)
    followup.resolve(owner, "author", "Time is insufficient. Hand over the draft only.")
    assert followup.before_finish(owner) == "incomplete"
    paper.update(manuscript=dict(pin, version=2, content_hash="v2"), checks_complete=True, gaps=[])
    assert not followup.consider(owner, result, request)
    assert followup.before_finish(owner) is None


@pytest.mark.asyncio
async def test_settled_answer_keeps_the_result_and_only_names_the_missing_check(owner):
    from core.session_driver import present_reply

    paper = dict(manuscript=dict(artifact_id="paper", version=9, content_hash="private-pin"),
                 checks_complete=False, pdf_verified=True, gaps=["PRIVATE_REVIEW_NOTE"])
    result = dict(child_run_id="author", current_delivery={"manuscript_evidence": [paper]})
    request = {"writing_work": {"scope": "complete_manuscript", "requested_outputs": ["pdf"],
                                "final_review_scope": "full"}}
    assert followup.consider(owner, result, request)
    followup.resolve(owner, "author", "No time to complete a second review.")
    answer = "差异为 1.375 个百分点，未达到启动后续对照的条件。"

    class Coordinator:
        async def chat(self, messages, **kwargs):
            return response(text=answer)

    outcome = await run_loop(load_harness("_orchestrator"), owner,
                             [LLMMessage(role="user", content=QUESTION)], Coordinator())
    assert outcome.status == "incomplete" and outcome.terminal_cause == "research_unresolved"
    assert outcome.final_text == answer
    delivered = present_reply(owner, outcome.status, outcome.final_text)
    assert delivered == answer + "\n\n论文第 9 版还缺全文独立审读记录。"
    assert present_reply(owner, outcome.status, delivered) == delivered
    # A later continuation may have another reason to stop. Only the current
    # receipt can keep the old review gap visible.
    paper["checks_complete"] = True
    followup.consider(owner, result, request)
    assert present_reply(owner, "incomplete", answer) == answer
    record_human_input(owner, "只看新的任务。")
    assert present_reply(owner, "incomplete", answer) == answer


def test_no_receipt_or_author_calls_for_research(owner):
    result = {"child_run_id": "writer", "child_node_type": "writing"}
    assert not followup.consider(owner, result, {"writing_work": {"scope": "focused_edit"}})
    assert followup.consider(owner, result, {"writing_work": {"final_review_scope": "full"}})
    paper = dict(manuscript=dict(artifact_id="paper", version=1, content_hash="v1"),
                 checks_complete=False, stage="needs_research", gaps=["Must test the alternative"])
    result["current_delivery"] = {"manuscript_evidence": [paper]}
    note = followup.consider(owner, result, {"writing_work": {"scope": "complete_manuscript"}})
    assert "Must test the alternative" in note
    assert len(owner.hook_state["_research_followup"]["pending"]) == 1
    followup.resolve(owner, "writer", "The control is not available.")
    assert followup.before_finish(owner) == "incomplete"


@pytest.mark.asyncio
async def test_explicit_reconsideration_returns_action_to_original_owner(owner, monkeypatch):
    class Analyst:
        reported = False

        async def chat(self, messages, **kwargs):
            if not self.reported:
                self.reported = True
                return response("report_scientific_assessment", {
                    "assessment": "The calibration changed on day two.", "direction_choice": LEAD})
            return response(text="Check the two calibrations.")

    class Coordinator:
        calls = 0

        async def chat(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return response("run_node", {"node_type": "analysis",
                    "node_inputs": {"reconsider_direction": True}}, call_id="direction")
            if self.calls == 2:
                returned = next(m for m in messages if m.tool_call_id == "direction")
                assert LEAD["distinguishing_evidence"] in returned.content
                entry, = owner.hook_state["_research_followup"]["pending"].values()
                return response("runtime_control", {"action": "resolve_research",
                    "child_run_id": entry["child_run_id"], "reasoning": "No samples survived."})
            return response(text="The remaining observations cannot distinguish the alternatives.")

    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kw: Analyst())
    model = Coordinator()
    result = await run_loop(load_harness("_orchestrator"), owner, [LLMMessage(role="user", content=QUESTION)], model)
    assert result.status == "completed" and model.calls == 3


def test_read_only_and_existing_replan_do_not_create_duplicate_work(owner):
    from core.side_effect_contract import declare_read_only

    result = {"child_run_id": "author", "child_node_type": "writing"}
    request = {"writing_work": {"final_review_scope": "full"}}
    assert not followup.consider(owner, dict(result, project_replan_handoff={"reason": "test"}), request)
    declare_read_only(owner, "Inspect only")
    assert not followup.consider(owner, result, request)
    assert not followup.before_finish(owner)


def test_budget_reminds_without_creating_work(owner, monkeypatch):
    from core import research_deadline as deadline

    assert not deadline.research_window_notice(owner)
    owner.research_deadline = {"accepted_at": "2026-01-01T09:00:00+00:00",
                               "closeout_at": "2026-01-01T09:10:00+00:00"}
    seconds = iter((600, 310, 300, 200, 120, 20, 0))
    monkeypatch.setattr(deadline, "remaining", lambda state: next(seconds))
    results = [deadline.research_window_notice(owner) for _ in range(7)]
    assert [bool(r) for r in results] == [False, False, True, False, True, False, False]
    assert not followup.before_finish(owner)


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting", [False, True])
async def test_last_allowed_turn_distinguishes_done_from_waiting(tmp_path, waiting):
    from tests.test_science_goal import session, turn

    calls = [response("runtime_control", {"action": "observe_later", "reasoning": "Waiting for records."})] if waiting else []
    _, [result], _ = await session(tmp_path, [*calls, "Status reported."], turn(None, max_turns=1))
    assert result["status"] == ("incomplete" if waiting else "completed")
    if waiting:
        assert result["stop_reason"] == "turn_limit"


@pytest.mark.parametrize("change", [{"action": "stop"}, {"action": "continue"}, {}])
def test_advice_alone_or_a_provisional_draft_does_not_force_work(owner, change):
    report = dict(artifact_id="proposal", version=1, content_hash="v1", direction_choice={**LEAD, **change})
    result = dict(child_run_id="analyst", returned_assessment=report)
    assert not followup.consider(owner, result, {})
    if not change:
        report["author_declared_provisional"] = True
    assert not followup.consider(owner, result, {}, handback=True)
    assert not followup.before_finish(owner)


def test_saved_mandate_and_whole_paper_share_the_native_author_request(owner):
    from nodes.writing.work_owner import direct_session_assignment
    from tests.test_science_goal import legacy_worker, policy

    goal = legacy_worker(owner, owner.root.parent)
    goal.declare(policy())
    goal.begin(policy(), "run_unattended")
    assert goal.running
    plan = direct_session_assignment(owner, {"complete_manuscript": True})["writing_work"]
    assert plan["final_review_scope"] == "full"
    assert set(plan["requested_outputs"]) == {"source", "pdf"}
    edit = {"edit_target": "main.tex"}
    assert "scope" not in direct_session_assignment(owner, edit)["writing_work"]
    result = {"child_run_id": "writer", "child_node_type": "writing"}
    assert not followup.consider(owner, result, {"writing_work": {"scope": "standalone_document"}})
    assert "整稿" in followup.consider(owner, result, edit)
    assert followup.before_finish(owner)
    assert followup.before_finish(owner) == "incomplete"
