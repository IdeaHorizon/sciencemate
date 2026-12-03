"""Normal research answers need neither dirty Git files nor fixed artifact types."""
import json
import pytest
from core.bootstrap import bootstrap
from core.agent_loop import LoopResult
from core.executor import execute_node, finalize_run
from core.harness import NodeHarness
from core.llm import LLMResponse
from core.state import State
from core.task_outcome import record_task_outcome
from shared.tools.run_node import _finish_child
from shared.tools.library.tasks import _get_task_list
from tests.test_project_workspace import _worktree

class _Answer:
    async def chat(self, messages, **kwargs):
        return LLMResponse(content="The supplied schema contains three fields; units were not supplied.",
            tool_calls=[], finish_reason="stop", usage={})

def _harness(node):
    return NodeHarness(node_type=node, system_prompt="Answer the actual inspection request.",
        tools=[], max_turns=3, required_output_artifact_types=["dataset"])

@pytest.mark.asyncio
async def test_read_only_project_answer_finishes_its_explicit_task_without_a_git_diff(tmp_path):
    bootstrap()
    parent=State.new("_orchestrator",tmp_path/"runs",project_worktree=_worktree(tmp_path))
    parent.project_root=tmp_path/"project-state"
    tasks=_get_task_list(parent)
    task=tasks.create(title="Inspect schema",description="Read and answer only.",owner_node="data",run_id=parent.run_id)
    tasks.start(task.id,owner_node="data")
    harness=_harness("data")
    summary=await execute_node("data",state_dir=tmp_path/"runs",parent_state=parent,
        harness_override=harness,llm=_Answer(),node_inputs={"spec":"Inspect schema; do not create files."})
    assert summary["status"]=="completed",summary
    assert summary["project_workspace"] is None
    assert summary["artifacts"]==[] and summary["node_task_outcome"] is None
    assert summary["artifact_output_observation"]["not_produced"]==["dataset"]
    assert not summary["missing_required_outputs"]
    _finish_child(parent,"data",{},summary,harness,None,task_id=task.id)
    assert tasks.get(task.id).status=="completed"

@pytest.mark.asyncio
@pytest.mark.parametrize("node",["literature","derivation"])
async def test_standalone_answer_is_not_disqualified_by_default_artifact_types(tmp_path,node):
    bootstrap()
    summary=await execute_node(node,state_dir=tmp_path/"runs",harness_override=_harness(node),llm=_Answer())
    assert summary["status"]=="completed" and summary["artifacts"]==[]
    assert summary["node_task_outcome"] is None
    assert summary["artifact_output_observation"]["workflow_blocking"] is False

@pytest.mark.asyncio
@pytest.mark.parametrize("actual,expected",[("failed","failed"),("incomplete","incomplete"),("void","incomplete")])
async def test_actual_loop_failure_is_preserved_without_fixed_output_requirements(tmp_path,actual,expected):
    bootstrap()
    state=State.new("literature",tmp_path/"runs")
    summary=await finalize_run(state,_harness("literature"),LoopResult("",1,status=actual),llm=None)
    assert summary["status"]==expected
    assert summary["node_task_outcome"] is None
    if actual=="void": assert summary["failure_subcategory"]=="blank_stop"

@pytest.mark.asyncio
async def test_explicit_partial_work_does_not_turn_into_success_without_output_gates(tmp_path):
    bootstrap()
    state=State.new("literature",tmp_path/"runs")
    record_task_outcome(state,"partial",detail="The requested raw measurements were unavailable.")
    summary=await finalize_run(state,_harness("literature"),LoopResult("Partial inspection only.",1),llm=None)
    assert summary["status"]=="incomplete"
    assert summary["node_task_outcome"]["outcome"]=="partial"

@pytest.mark.asyncio
async def test_actual_provider_protocol_leak_remains_incomplete_without_an_artifact_gate(tmp_path):
    from core.agent_loop import run_loop
    from core.llm import LLMMessage
    class _WireLeak:
        async def chat(self, messages, **kwargs):
            response=LLMResponse(content="Provider protocol decoding failed after recovery.",tool_calls=[],finish_reason="stop",usage={})
            response.protocol_leak=True
            response.leak_kind="dsml"
            return response
    bootstrap();state=State.new("literature",tmp_path/"runs")
    harness=_harness("literature")
    result=await run_loop(harness,state,[LLMMessage(role="user",content="Inspect schema.")],_WireLeak())
    assert result.status=="incomplete" and result.terminal_cause=="provider_protocol"
    summary=await finalize_run(state,harness,result,llm=None)
    assert summary["status"]=="incomplete" and not summary["missing_required_outputs"]
