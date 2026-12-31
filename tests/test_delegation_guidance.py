"""Inspect the two actual model requests, including late-mounted batch work."""
import json

import pytest

from core import callee_policy, task_constraints
from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.context_engine import build_messages
from core.llm import LLMResponse
from core.loader import list_harnesses, load_harness
from core.state import State
from core.tool_registry import get_tool


async def requests(tmp_path, constraints=None):
    bootstrap()
    state = State.new("_orchestrator", tmp_path, project_id="project", session_id="session")
    if constraints:
        task_constraints.save(state, constraints)
    harness = load_harness(state.node_type)
    history = []

    class Model:
        async def chat(self, messages, **kwargs):
            history.append({t["function"]["name"]: t["function"]["parameters"]["properties"]
                            for t in kwargs["tools"]})
            if len(history) == 1:
                return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
                    "id": "discover", "type": "function", "function": {
                        "name": "discover_tools", "arguments": json.dumps({"group": "project"})}}])
            return LLMResponse(content="done", finish_reason="stop", usage={}, tool_calls=[])

    await run_loop(harness, state, build_messages(harness, state, {}), Model())
    first, second = history
    assert "run_nodes_parallel" not in first
    single = first["run_node"]
    batch = second["run_nodes_parallel"]["jobs"]["items"]["properties"]
    for key in ("node_type", "node_inputs", "task", "verification_depth", "deliverable"):
        assert single[key] == second["run_node"][key] == batch[key]
    return single


@pytest.mark.asyncio
async def test_all_specialists_reach_both_dispatch_paths(tmp_path):
    dispatch = await requests(tmp_path)
    text = dispatch["node_type"]["description"]
    specialists = set(list_harnesses()) - {"_orchestrator", "editor"}
    assert "editor —" not in text
    # Check the actual shipped contracts, including services and optional specialists.
    for name in specialists:
        brief = load_harness(name).delegation_summary
        assert brief and text.count(f"{name} — {brief}") == 1
    literature = next(line for line in text.splitlines() if line.startswith("literature —"))
    assert set(load_harness("literature").expected_outputs) == {
        "survey_report", "literature_index", "literature_evidence_package"}
    assert all(kind in literature for kind in load_harness("literature").expected_outputs)
    assert "_orchestrator —" not in text
    full = get_tool("run_node").parameters_schema["properties"]["node_inputs"]
    for field in ("reconsider_direction", "manuscript_review"):
        assert dispatch["node_inputs"]["properties"][field] == full["properties"][field]
        assert full["properties"][field]["type"] == "boolean"
        assert field not in dispatch["node_inputs"].get("required", [])


def test_editor_has_no_workspace_tools_or_delegation_authority(tmp_path):
    bootstrap()
    harness = load_harness("editor")
    editor = State.new("editor", tmp_path)
    editor._parent_callable_nodes = ["*"]
    callee_policy.bind(editor, harness)
    assert callee_policy.effective(editor) == callee_policy.available(editor) == []
    assert set(harness.tools) == {
        "editor_read", "editor_plan", "editor_edit", "editor_submit", "read_tool_result",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["_orchestrator", "writing"])
async def test_no_model_dispatch_can_open_a_private_editor(tmp_path, caller):
    from shared.tools.run_node import _run_node_tool, _run_nodes_parallel

    bootstrap()
    parent = State.new(caller, tmp_path)
    callee_policy.bind(parent, load_harness(caller))
    assert ("editor" in callee_policy.available(parent)) == (caller == "writing")
    job = {"node_type": "editor", "read_only": True, "task": "Edit this paper."}
    single = await _run_node_tool(parent, **job)
    batch = await _run_nodes_parallel(parent, jobs=[job])
    for result in (single, batch["results"][0]):
        assert result["status"] == "error"
        assert result["error_code"] == "editor_assignment_required"
        assert not result.get("child_run_id")


@pytest.mark.asyncio
async def test_scope_is_local_even_under_wildcard(tmp_path):
    bootstrap()
    original = json.dumps(get_tool("run_node").parameters_schema)
    narrow = await requests(tmp_path / "one", task_constraints.TaskConstraints(
        new_experiment_execution=False, disallowed_callees=("writing",)))
    other = await requests(tmp_path / "two", task_constraints.TaskConstraints(
        allowed_callees=("experiment", "writing")))
    first = narrow["node_type"]["description"]
    second = other["node_type"]["description"]
    assert "analysis —" in first and "analysis —" not in second
    assert "manuscript_review" in narrow["node_inputs"]["properties"]
    assert "manuscript_review" not in other["node_inputs"]["properties"]
    for name in ("experiment", "writing"):
        assert f"{name} —" not in first and f"{name} —" in second
    assert json.dumps(get_tool("run_node").parameters_schema) == original


def test_research_planning_is_visible_before_and_after_results():
    bootstrap()
    analysis = load_harness("analysis")
    assert {"reconsider_direction", "hypothesis_iteration"} <= analysis.expected_inputs.keys()
    assert "research_plan" in analysis.expected_outputs
    assert {"evolve_hypothesis", "report_scientific_assessment"} <= set(analysis.tools)
    for responsibility in ("选题", "假设", "研究计划", "对照", "复算", "改判"):
        assert responsibility in analysis.delegation_summary
    assert "无需先立项" in load_harness("_orchestrator").system_prompt


@pytest.mark.parametrize("node,capability,tools", [
    ("derivation", "Lean", {"check_lean", "find_counterexample"}),
    ("observation", "档案", {"read_file", "save_artifact"}),
    ("experiment", "复现", {"submit_job", "verify_dataset_consumption"}),
    ("data", "清洗", {"data_web_download", "deliver_data"}),
    ("literature", "原文", {"search_papers", "finalize_evidence_package"}),
    ("postprocess", "示意图", {"render_figure", "inspect_figure"}),
    ("writing", "简报", {"begin_manuscript", "publish_reader_copy"}),
    ("_reviewer", "独立", {"inspect_manuscript", "submit_scientific_review"}),
    ("_curator", "知识库", {"scan_artifact_disagreements", "create_claim"}),
])
def test_specialist_responsibilities_have_operational_support(node, capability, tools):
    bootstrap()
    harness = load_harness(node)
    assert capability in harness.delegation_summary
    assert tools <= set(harness.tools)
    if node == "observation":
        assert {"search_protocol", "observation_log", "observation_results"} <= harness.expected_outputs.keys()


def test_cached_declarations_track_live_edits_without_sharing_mutable_fields(tmp_path):
    bootstrap()
    path = tmp_path / "analysis" / "harness.yaml"
    path.parent.mkdir()
    path.write_text("node_type: analysis\ndelegation_summary: first\ntools: [read_file]\n")
    first = load_harness("analysis", tmp_path)
    first.tools.append("unique-to-one-call")
    assert "unique-to-one-call" not in load_harness("analysis", tmp_path).tools
    path.write_text(path.read_text().replace("first", "other"))
    assert load_harness("analysis", tmp_path).delegation_summary == "other"
    assert first.delegation_summary == "first"
