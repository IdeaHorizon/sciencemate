"""The coordinator cannot trade critical evidence for a disclaimer on continuation."""
import json
from types import SimpleNamespace

import pytest

from core import child_dispatch, continuous_research as research, manuscript_evidence as evidence, run_history
from core.agent_loop import run_loop
from core.llm import LLMMessage
from core.loader import load_harness
from core.research_intake import record_human_input
from nodes.writing.tests.test_complete_work_owner_loop import response
from shared.tools.run_node import _run_node_tool
from tests.test_research_followup import LEAD, QUESTION, owner, project  # noqa: F401

PAPER = {"complete_manuscript": True, "writing_work": {"requested_outputs": ["source", "pdf"]}}


def attempt(owner, node="derivation", status="incomplete"):
    key = f"1797953667-{node}-{status}"
    directory = owner.root.parent / key
    directory.mkdir()
    summary = dict(run_id=key, node_type=node, project_id=owner.project_id,
                   session_id=owner.session_id, status=status, missing_required_outputs=[])
    if status == "incomplete":
        summary.update(failure_category="output_limit", failure_subcategory="zero_output_truncation")
    (directory / "summary.json").write_text(json.dumps(summary))
    owner.append_transcript("subagent_call_end", child_node_type=node, child_run_id=key, child_status=status)
    return key


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unattended", "continuous_research"])
async def test_continue_cannot_dispatch_a_draft_in_place_of_missing_research(owner, mode, monkeypatch):
    owner.hook_state["autonomy_mode"] = mode
    owner.hook_state["_callable_nodes"].append("writing")
    owner.unattended_submission_id = "first"
    ids = {attempt(owner), attempt(owner, "experiment")}
    records = run_history.load_runs(owner.root.parent, project_id=owner.project_id,
                                    session_id=owner.session_id, limit=0)
    assert {r.run_id for r in records if not r.is_completed} == ids
    owner.unattended_submission_id = "second"
    record_human_input(owner, "继续研究直到形成论文。")
    assert "zero_output_truncation" in evidence.unfinished_notice(owner)

    def unexpected(**kwargs):
        pytest.fail("Writing started before the scientific review")

    monkeypatch.setattr("shared.tools.run_node._run_child_dispatch", unexpected)
    blocked = await _run_node_tool(owner, "writing", node_inputs=PAPER, task="写成初稿，缺口列为局限。")
    assert blocked["child_started"] is False and blocked["error_code"] == "unresolved_research_evidence"
    assert {gap["run_id"] for gap in blocked["evidence_gaps"]} == ids
    for scope in ["standalone_document", "focused_edit", "read_only"]:
        assert evidence.before_manuscript(owner, {"writing_work": {"scope": scope}}) is None
    attempt(owner, status="completed")
    hold = evidence.before_manuscript(owner, {"writing_work": {"scope": "complete_manuscript"}})
    assert [gap["node"] for gap in hold["evidence_gaps"]] == ["experiment"]
    attempt(owner, "experiment", "completed")
    assert evidence.before_manuscript(owner, PAPER)["evidence_gaps"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", [
    "valid", "pivot", "stop", "superseded", "premature", "fresh",
    "insufficient", "missing_source", "missing_case", "unaddressed", "direction_only",
])
async def test_article_needs_a_current_case_and_actual_sources(owner, monkeypatch, variant):
    interrupted = attempt(owner)
    raw = owner.project_worktree / "observations.txt"
    raw.write_text("paired difference under matched calibration = 0.15 +/- 0.01")

    def redesign():
        research.report_blocker(owner, "原假设失效", [], "")
        for node in ("literature", "analysis"):
            result = dict(child_status="completed", child_run_id=node, child_node_type=node)
            if node == "analysis":
                result["returned_assessment"] = dict(
                    artifact_id="new_design", version=1, content_hash="a" * 64, direction_choice=LEAD
                )
            research.note_child(owner, {"replan_stage": research.dispatch_stage(owner)}, result)
        assert "最小推导" in research.next_step(owner)

    if variant in {"stop", "pivot", "superseded", "premature", "fresh", "direction_only"}:
        owner.hook_state.update(autonomy_mode=research.MODE, continuous_loop=True)
    if variant == "premature":
        research.report_blocker(owner, "原假设失效", [], "")
    if variant == "fresh":
        redesign()
    decision = dict(LEAD, action=variant if variant in {"stop", "pivot"} else "continue")
    case = dict(claim="The reversal survives matched calibration.",
                contribution="Controls distinguish the artifact proposed by prior work.",
                critical_tests="Matched calibration resolved a difference of 0.15 +/- 0.01.",
                remaining_limits="Single instrument. No claim about a universal effect.",
                resolved_runs=[dict(run_id=interrupted, resolution="irrelevant",
                                    basis="The claim is empirical and independent of the proposed mechanism.")])
    if variant == "unaddressed":
        case.pop("resolved_runs")
    payload = dict(assessment=case["claim"], disposition="retain", direction_choice=decision,
                   basis="insufficient_evidence" if variant == "insufficient" else "existing_evidence",
                   evidence_paths=["missing" if variant == "missing_source" else str(raw)])
    if variant != "missing_case":
        payload["manuscript_case"] = case

    class Analyst:
        model = "scripted"
        reported = False

        async def chat(self, messages, **kwargs):
            if not self.reported:
                dispatch, = child_dispatch.load(owner, "direction")
                actual = dispatch["execution"]["node_inputs"]
                assert actual["reconsider_direction"] is True and "manuscript_review" not in actual
                if variant == "direction_only":
                    assert "manuscript_evidence" not in dispatch and "review_protocol" not in dispatch
                else:
                    assert dispatch["requested_inputs"]["manuscript_review"] is True
                    assert dispatch["review_protocol"] == 2
                    assert "research_target_binding" in dispatch and "manuscript_evidence" in dispatch
                if variant == "superseded":
                    redesign()
                self.reported = True
                return response("report_scientific_assessment", payload)
            return response(text=case["claim"])

    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kw: Analyst())

    class Coordinator:
        called = False

        async def chat(self, messages, **kwargs):
            if not self.called:
                self.called = True
                if variant == "direction_only":
                    return response("run_node", {"node_type": "analysis", "task": "Design a better control.",
                        "node_inputs": {"reconsider_direction": True}}, call_id="direction")
                return response("run_node", {"node_type": "analysis",
                    "node_inputs": {"manuscript_review": True}}, call_id="direction")
            return response(text="The matched calibration has been checked.")

    result = await run_loop(load_harness("_orchestrator"), owner,
                            [LLMMessage(role="user", content=QUESTION)], Coordinator())
    report = result.tool_calls[0]["result"]["returned_assessment"]
    meta = owner.read_artifact(report["artifact_id"])["metadata"]
    if variant == "direction_only":
        assert meta["question"] == "Design a better control."
        assert meta["manuscript_case"] == case  # Even a volunteered, well-formed case cannot authorize writing.
        assert evidence.before_manuscript(owner, dict(PAPER))["child_started"] is False
        return
    assert interrupted in meta["question"] and "manuscript_case" in meta["question"]
    inputs = dict(PAPER)
    if variant in {"stop", "pivot"}:
        assert "重新调研文献" in result.tool_calls[0]["result"]["research_followup"]
        assert LEAD["rationale"] in research.next_step(owner)
    if variant in {"superseded", "premature"}:
        assert research.next_step(owner) in evidence.before_manuscript(owner, inputs)["error"]
    if variant not in {"valid", "fresh"}:
        assert evidence.before_manuscript(owner, inputs)["child_started"] is False
        return
    assert not research.next_step(owner)
    assert evidence.before_manuscript(owner, inputs) is None
    assert inputs["scientific_assessment_refs"][0]["content_hash"] == report["content_hash"]
    assert not evidence.unfinished_notice(owner)
    original = raw.read_text()
    raw.write_text("calibration invalid")
    assert evidence.before_manuscript(owner, inputs)
    raw.write_text(original)
    assert not evidence.before_manuscript(owner, inputs)
    with monkeypatch.context() as patch:
        patch.setattr(evidence, "active_children", lambda _: [SimpleNamespace(node_type="experiment")])
        assert evidence.before_manuscript(owner, inputs)["error_code"] == "pending_research_evidence"
    attempt(owner, "experiment", "completed")
    assert evidence.before_manuscript(owner, inputs)


def test_continuous_research_requires_review_even_for_inline_calculations(owner):
    assert evidence.before_manuscript(owner, PAPER) is None
    owner.hook_state["autonomy_mode"] = "continuous_research"
    assert evidence.before_manuscript(owner, PAPER)["child_started"] is False
    assert evidence.before_manuscript(owner, {"task": "写初稿"})["child_started"] is False


@pytest.mark.asyncio
async def test_manuscript_review_requires_explicit_fresh_coordinator_assignment(owner, monkeypatch):
    async def unexpected(*args, **kwargs):
        pytest.fail("Conflicting or implicit review was sent to a child")

    monkeypatch.setattr("shared.tools.run_node._run_child_dispatch", unexpected)
    paper = {"manuscript_review": True}
    held = await _run_node_tool(owner, "analysis", node_inputs=paper)
    assert held["error_code"] == "no_research_review"
    owner.hook_state["autonomy_mode"] = research.MODE
    (owner.project_worktree / "stale.json").write_text(json.dumps(paper))
    for request in [
        {"node_inputs": {**paper, "reconsider_direction": True}},
        {"node_inputs": {**paper, "mode": "reader_edition"}},
        {"node_inputs": {**paper, "brief_source": "session_request", "return_artifact": "scientific_assessment",
                         "material_paths": ["stale.json"]}},
        {"node_inputs": {"manuscript_review": "true"}},
        {"node_inputs": paper, "resume_run_id": "previous"},
        {"node_inputs": paper, "read_only": True},
        {"node_inputs_file": "stale.json"},
        {"manuscript_review": True},
    ]:
        result = await _run_node_tool(owner, "analysis", **request)
        assert result["error_code"] == "invalid_review_request" and result["child_started"] is False, result
    result = await _run_node_tool(owner, "writing", node_inputs=paper)
    assert result["error_code"] == "invalid_review_request" and result["child_started"] is False


@pytest.mark.asyncio
async def test_old_accepted_direction_review_reuses_exact_launch(owner, monkeypatch):
    # Recovery must precede interpreting either the new flag or current evidence.
    request = {"reconsider_direction": True}
    launch = {
        "node_type": "analysis",
        "call_id": "old-call",
        "requested_input_source": {"node_inputs": request, "task": None, "node_inputs_file": None},
        "execution": {"node_inputs": {**request, "task": "Original manuscript commission."}},
        "manuscript_evidence": [],
    }
    owner._recovering_child_call = "old-call"
    monkeypatch.setattr(child_dispatch, "checkpoint", lambda _: {"child_dispatches": {"old": launch}})

    async def resume(state, record):
        assert record is launch
        return {"resumed": True}

    monkeypatch.setattr("shared.tools.run_node._resume_child_dispatch", resume)
    assert await _run_node_tool(owner, "analysis", node_inputs=request) == {"resumed": True}
