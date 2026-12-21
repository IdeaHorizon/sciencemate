"""The scientific owner can publish an interim answer and still use the rest of its actual assignment."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from core.agent_loop import _persist_messages_checkpoint
from core.bootstrap import bootstrap
from core.conversation_store import restore_snapshot, state_snapshot
from core.harness import NodeHarness
from core.llm import LLMMessage
from core.loop_hooks import HookContext, get_loop_hook, run_on_turn_end
from core.state import State
from core.tool_registry import execute
from nodes.analysis import assessment_window
from nodes.analysis.hooks import _return_requested_assessment
from nodes.analysis.tests.test_direction_choice import choice


def _state(tmp_path, inputs):
    bootstrap()
    state = State.new("analysis", tmp_path)
    state.parent_dispatch_id = "assigned"
    state.hook_state["node_inputs"] = inputs
    clock = datetime.now(timezone.utc)
    state.research_deadline = {
        "accepted_at": (clock-timedelta(seconds=380)).isoformat(),
        "closeout_at": (clock+timedelta(seconds=280)).isoformat(),
        "deadline_at": (clock+timedelta(seconds=340)).isoformat(),
        "origin_run_id": "research-project",
    }
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,payload", [
    ("execute_python", {"status": "success", "stdout_tail":"4 cases disagree", "returncode":0}),
    ("run_bash", {"status": "success", "stdout_tail":"count: 4", "returncode":0}),
    ("read_file", {"status": "success", "content":"The two treatments were applied to different populations."}),
])
async def test_registered_hook_offers_once_then_the_author_can_deposit_and_revise(tmp_path, monkeypatch, tool, payload):
    state = _state(tmp_path, {"reconsider_direction":True, "task":"Choose what to study."})
    h = get_loop_hook("analysis_round_state")
    ctx = HookContext(NodeHarness(node_type="analysis"),state,[],9)
    assert not assessment_window.offer(ctx)
    ctx.tool_call_records=[{"name":tool,"args":{},"result":payload}]
    await run_on_turn_end([h], ctx)
    monkeypatch.setattr(assessment_window, "remaining", lambda s: 500)
    assert not assessment_window.offer(ctx)
    monkeypatch.setattr(assessment_window, "remaining", lambda s: 280)
    notice=h.on_turn_start(ctx)
    assert any("report_scientific_assessment(provisional=true)" in m.content for m in notice)
    event=next(e for e in map(json.loads, state.transcript_path.read_text().splitlines()) if e["event"]=="scientific_assessment_window_offered")
    assert event["observation"]=={"tool":tool,"turn":9}
    # Live reopen of the same request must not restart the reminder.
    restored = _state(tmp_path/"reopen", {})
    restored.run_id, restored.parent_dispatch_id, restored.research_deadline = state.run_id, state.parent_dispatch_id, state.research_deadline
    restore_snapshot(restored,state_snapshot(state))
    assert not assessment_window.offer(HookContext(ctx.harness,restored,[],10))
    assert not state.list_artifacts("analysis_report") and "_loop_terminal" not in state.hook_state
    partial = {"assessment":"The treatment interval differs across the two cohorts. The causal effect is unidentified.",
               "disposition":"unresolved","basis":"insufficient_evidence","provisional":True}
    first=await execute("report_scientific_assessment",state,**partial)
    repeat=await execute("report_scientific_assessment",state,**partial)
    assert first["status"]=="success" and first["assessment_available"] and not first["task_completion_implied"]
    assert repeat["version"]==first["version"] and repeat["reused"]
    assert state.read_artifact(first["id"])["content"] == partial["assessment"]
    assert state.read_artifact(first["id"])["metadata"]["author_declared_provisional"] is True
    assert _return_requested_assessment(ctx) is None and "_loop_terminal" not in state.hook_state
    updated=await execute("report_scientific_assessment",state,assessment="The newly paired observation changes the choice.",
                          direction_choice=choice("pivot"))
    assert updated["version"]==first["version"]+1 and not updated["task_completion_implied"]
    assert "author_declared_provisional" not in state.read_artifact(first["id"])["metadata"]


@pytest.mark.parametrize("inputs,observed,remaining,expect", [
    ({"task":"Please choose a research direction and give a scientific judgment."},True,200,False),
    ({"required_outcome":"Choose a direction"},True,200,False),
    ({"return_artifact":"scientific_assessment"},True,100,True),
    ({"reconsider_direction":True},False,100,False),
    ({"reconsider_direction":True},True,0,False),
])
def test_scope_and_clock_without_inventing_a_legacy_assignment(tmp_path,monkeypatch,inputs,observed,remaining,expect):
    state=_state(tmp_path,inputs)
    ctx=HookContext(NodeHarness(node_type="analysis"),state,[],7,
                    [{"name":"run_bash","result":{"status":"success","returncode":0 if observed else 1,"stdout_tail":"counts"}}])
    monkeypatch.setattr(assessment_window,"remaining",lambda _:remaining)
    assessment_window.observe(ctx)
    assert bool(assessment_window.offer(ctx))==expect
    state.research_deadline=None
    assert assessment_window.offer(ctx) is None


@pytest.mark.asyncio
async def test_assigned_returns_need_explicit_decisions_and_can_be_settled_separately(tmp_path, monkeypatch):
    from core import runtime_phase, study_feedback

    state = _state(tmp_path, {"task": "Check the observations.", "return_artifact": "scientific_assessment"})
    state.project_root = tmp_path / "project"
    state.session_id = "same-study"
    parent = State.new("_orchestrator", tmp_path, session_id=state.session_id)
    state.parent_run_id = parent.run_id
    parent.project_root = state.project_root
    for key in ("trial-a", "trial-b", "other"):
        study_feedback.record_return(parent, {
            "dispatch_id": key, "child_run_id": "experiment-" + key,
            "child_status": "completed", "child_node_type": "experiment",
            "comparison": {"inferred_after_return": True, "source": {"artifact_id": key}},
            "returned_artifacts": [],
        }, diagnostic=True)
    monkeypatch.setattr(runtime_phase, "parent_subject", lambda *_: {"study_returns": {"trial-a": "", "trial-b": ""}})
    state.hook_state["assessed_study_dispatches"] = {"trial-a": {"version": 1}}
    ctx = HookContext(NodeHarness(node_type="analysis"), state, [], 1)
    args = {"assessment": "Trial trial-a and trial-b are inconclusive."}
    for extra in ({}, {"study_dispatch_id": "other"}):
        bad = await execute("report_scientific_assessment", state, **args, **extra)
        assert bad["status"] == "error" and all(k in bad["error"] for k in ("study_dispatch_id", "trial-a", "trial-b"))
    assert not state.list_artifacts("analysis_report")
    draft = await execute("report_scientific_assessment", state, **args, provisional=True)
    assert draft["status"] == "success" and draft["author_declared_provisional"]
    assert set(assessment_window.pending_studies(state)) == {"trial-a", "trial-b"}
    assert "trial-a" in _return_requested_assessment(ctx)[0].content
    first = await execute("report_scientific_assessment", state, **args, study_dispatch_id="trial-a")
    assert first["status"] == "success", first
    assert assessment_window.pending_studies(state) == ["trial-b"]
    second = await execute("report_scientific_assessment", state, **args, study_dispatch_ids=["trial-b"])
    assert second["status"] == "success", second
    assert _return_requested_assessment(ctx) is None
    assert {r["dispatch_id"] for r in study_feedback.study_status(state) if r["owed_by"]} == {"other"}


@pytest.mark.asyncio
async def test_already_signed_answer_and_returned_scientific_study(tmp_path):
    state=_state(tmp_path,{"return_artifact":"scientific_assessment","task":"Adjudicate the measurement."})
    ctx=HookContext(NodeHarness(node_type="analysis"),state,[],5,
                    [{"name":"read_file","result":{"status":"success","content":"Instrument readings"}}])
    assessment_window.observe(ctx)
    await execute("report_scientific_assessment",state,assessment="The measurements agree.",disposition="retain")
    assert not assessment_window.offer(ctx)
    state.hook_state["returned_study_comparisons"]={"job":{"analysis_run_id":state.run_id,"dispatch_id":"job"}}
    notice=assessment_window.offer(ctx)
    assert "job" in notice[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize("resume,dispatch,extra,expected", [
    (False,"one",{"reconsider_direction":True},True),
    (True,"one",{},True),
    (True,"different",{"required_outcome":"Return the review response."},False),
    (True,"different",{"task":"Choose a new course.","reconsider_direction":True},True),
    (True,"different",{},False),
])
async def test_real_executor_marks_only_current_dispatch(tmp_path,monkeypatch,resume,dispatch,extra,expected):
    from core.executor import execute_node
    from core.pause import clear_all
    bootstrap()
    clear_all()
    runs=tmp_path/"runs"
    state=State.new("analysis",runs)
    state.hook_state["node_inputs"]={"task":"Earlier topic.","reconsider_direction":True}
    state.hook_state["_analysis_dispatch_assignment"]={"parent_dispatch_id":"one","reconsider_direction":True,"return_artifact":None}
    _persist_messages_checkpoint(state,[LLMMessage(role="user",content="Earlier assignment")],turn=2)
    h=NodeHarness(node_type="analysis",system_prompt="Analysis",tools=[],max_turns=5,kb_query="_disable",required_outputs=[])
    async def at_normal_loop(harness,current,messages,llm):
        assert assessment_window.assignment(current).get("reconsider_direction") is expected
        if resume:
            assert current.hook_state["node_inputs"].get("reconsider_direction") is True
        raise RuntimeError("Scope observed before the model call")
    monkeypatch.setattr("core.executor.run_loop",at_normal_loop)
    monkeypatch.setattr("core.custom_loop.resolve_custom_loop",lambda _:None)
    with pytest.raises(RuntimeError,match="Scope observed"):
        await execute_node("analysis",state_dir=runs,resume_run_id=state.run_id if resume else None,
                           parent_dispatch_id=dispatch,harness_override=h,node_inputs=extra)
    clear_all()
