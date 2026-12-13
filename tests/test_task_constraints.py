"""Regression tests for #1338 and #1383 Item D: monotonic task constraints & capability gating."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from core import bootstrap, callee_policy, runtime_capabilities, task_constraints
from core.state import State
from core.tool_registry import execute, list_tools_for_node
from shared.tools import run_node


def test_task_constraints_narrow_monotonically_and_persist(tmp_path: Path):
    parent = State(run_id="parent-1", node_type="_orchestrator", root=tmp_path / "p")
    saved = task_constraints.bind_from_inputs(
        parent,
        {
            "task_constraints": {
                "external_retrieval": False,
                "new_experiment_execution": False,
                "reason": "local asset verification only",
            }
        },
    )
    assert saved.external_retrieval is False
    assert saved.external_download is False
    assert saved.new_experiment_execution is False
    assert "experiment" in saved.effective_disallowed_callees()
    assert (tmp_path / "p" / "task_constraints.json").is_file()

    # Child attempting to widen external_retrieval=True / new_experiment_execution=True MUST fail to widen.
    child = State(run_id="child-1", node_type="analysis", root=tmp_path / "c")
    merged = task_constraints.bind_from_inputs(
        child,
        {
            "task_constraints": {
                "external_retrieval": True,
                "external_download": True,
                "new_experiment_execution": True,
                "allowed_callees": ["analysis", "experiment"],
            }
        },
        parent_state=parent,
    )
    assert merged.external_retrieval is False
    assert merged.external_download is False
    assert merged.new_experiment_execution is False
    assert "experiment" in merged.effective_disallowed_callees()


def test_external_retrieval_tools_hidden_and_fail_closed_while_local_tools_remain(tmp_path: Path):
    bootstrap.bootstrap()
    state = State(run_id="lit-1", node_type="literature", root=tmp_path)

    whitelist = ["search_papers", "arxiv_search", "web_search", "web_fetch", "read_file", "search_kb"]
    # Unconstrained: external retrieval tools are present.
    before_names = {t.name for t in list_tools_for_node("literature", whitelist, state=state)}
    assert "search_papers" in before_names
    assert "web_search" in before_names

    # Constrain external_retrieval=False: tools vanish from schema and fail closed on dispatch.
    task_constraints.save(
        state,
        task_constraints.TaskConstraints(
            external_retrieval=False,
            external_download=False,
            source="test",
            reason="offline benchmark",
        ),
    )
    after_names = {t.name for t in list_tools_for_node("literature", whitelist, state=state)}
    assert "search_papers" not in after_names
    assert "arxiv_search" not in after_names
    assert "web_search" not in after_names
    assert "web_fetch" not in after_names
    # Local tools remain available!
    assert "read_file" in after_names
    assert "search_kb" in after_names

    assert runtime_capabilities.has_runtime_capability(state, runtime_capabilities.EXTERNAL_RETRIEVAL_CAPABILITY) is False
    res = asyncio.run(execute("web_search", state, query="test"))
    assert res["status"] == "error"
    assert res["required_runtime_capability"] == "external_retrieval"


def test_run_node_blocks_experiment_when_disallowed_by_task_constraints(tmp_path: Path):
    state = State(run_id="orch-1", node_type="_orchestrator", root=tmp_path)
    callee_policy.bind(
        state,
        SimpleNamespace(node_type="_orchestrator", version="1.0", callable_nodes=["analysis", "experiment", "writing"]),
    )
    task_constraints.bind_from_inputs(
        state,
        {"research_goal": {"constraints": ["asset_verification_only", "no_external_retrieval"]}},
    )
    assert "experiment" not in callee_policy.effective(state)
    assert "analysis" in callee_policy.effective(state)

    res = asyncio.run(
        run_node._run_node_tool(
            state,
            node_type="experiment",
            node_inputs={"research_question": "Run a new benchmark"},
        )
    )
    assert res["status"] == "error"
    assert res.get("error_code") == "callee_disallowed_by_task_constraints"


def test_local_data_assignment_does_not_disable_literature_or_experiments(tmp_path, monkeypatch):
    from core.loader import load_harness

    bootstrap.bootstrap()
    parent = State.new(node_type="_orchestrator", base_dir=tmp_path / "runs")
    callee_policy.bind(parent, load_harness("_orchestrator"))
    children = {}

    async def start_child(state, node_type, node_inputs, *args):
        child = State.new(node_type=node_type, base_dir=tmp_path / "runs")
        task_constraints.bind_from_inputs(child, node_inputs, parent_state=state)
        children[node_type] = child
        return {"status": "success"}

    monkeypatch.setattr(run_node, "_run_child_dispatch", start_child)
    monkeypatch.setattr("core.llm.LLMClient", lambda: None)
    jobs = [
        {"node_type": "data", "task": "Prepare the supplied records.",
         "task_constraints": {"external_retrieval": False, "new_experiment_execution": False}},
        {"node_type": "literature", "task": "Check the latest papers.",
         "task_constraints": {"external_retrieval": True, "external_download": False}},
    ]
    result = asyncio.run(run_node._run_nodes_parallel(parent, jobs, max_parallel=1))
    assert result["successes"] == 2, result
    offline = task_constraints.load(children["data"])
    assert not offline.external_retrieval and not offline.new_experiment_execution
    literature = children["literature"]
    assert not task_constraints.load(literature).external_download
    tools = list_tools_for_node("literature", ["search_papers"], state=literature)
    assert [tool.name for tool in tools] == ["search_papers"]
    assert not task_constraints.load(parent).is_constrained()
    assert not (parent.root / "task_constraints.json").exists()
    result = asyncio.run(run_node._run_node_tool(parent, "experiment", task="Run the simulation."))
    assert result["status"] == "success"
    assert task_constraints.load(children["experiment"]).new_experiment_execution


def test_wildcard_does_not_override_a_ban_on_an_experiment(tmp_path):
    state = State(run_id="parent", node_type="_orchestrator", root=tmp_path)
    callee_policy.bind(state, SimpleNamespace(version="1.0", callable_nodes=["*"]))
    task_constraints.bind_from_inputs(state, {"task_constraints": {"new_experiment_execution": False}})
    result = asyncio.run(run_node._run_node_tool(
        state, "experiment", task="Run a trial.", task_constraints={"new_experiment_execution": True},
    ))
    assert result.get("error_code") == "callee_disallowed_by_task_constraints"


def test_rejected_assignment_does_not_change_existing_parent_limits(tmp_path):
    state = State(run_id="parent", node_type="_orchestrator", root=tmp_path)
    callee_policy.bind(state, SimpleNamespace(version="1.0", callable_nodes=["*"]))
    existing = task_constraints.bind_from_inputs(state, {"intake": {"constraints": ["offline_only"]}})
    result = asyncio.run(run_node._run_node_tool(
        state, "experiment", task="Run a trial.", task_constraints={"new_experiment_execution": False},
    ))
    assert result.get("error_code") == "callee_disallowed_by_task_constraints"
    assert task_constraints.load(state) == existing
    restored = State(run_id="parent", node_type="_orchestrator", root=tmp_path)
    assert task_constraints.load(restored) == existing


def test_repeated_child_restore_keeps_the_same_explanation_and_policy(tmp_path):
    tc = task_constraints
    parent = State(run_id="parent", node_type="_orchestrator", root=tmp_path / "p")
    inherited = tc.save(parent, tc.TaskConstraints(
        external_retrieval=False, reason="Use local data; no network",
    ))
    branch = tc.TaskConstraints(
        new_experiment_execution=False, reason="Review existing results",
        disallowed_callees=("data",),
    )
    dispatch = tc.narrow(inherited, branch).to_dict()
    for _ in range(10):
        child = State(run_id="child", node_type="analysis", root=tmp_path / "c")
        bound = tc.bind_from_inputs(child, {"task_constraints": dispatch}, parent_state=parent)
        assert bound.to_dict() == dispatch
        assert tc.load(child).to_dict() == dispatch
        assert tc.load(parent) == inherited
        assert not (bound.external_retrieval or bound.external_download or bound.new_experiment_execution)


def test_merged_reasons_retain_whole_statements_and_never_determine_permissions():
    tc = task_constraints
    a = tc.TaskConstraints(external_retrieval=False, reason="Use local data; no network")
    b = tc.TaskConstraints(new_experiment_execution=False, reason="Check only")
    c = tc.TaskConstraints(disallowed_callees=("data",), reason="Use local")
    combined = tc.narrow(tc.narrow(a, b), c)
    assert combined.reason == "Use local data; no network; Check only; Use local"
    for part in (a, b, c, tc.narrow(a, b), tc.narrow(b, c)):
        assert tc.narrow(part, combined).reason == combined.reason
        assert tc.narrow(combined, part).reason == combined.reason
    # Repeating the text must still enforce a new restriction.
    again = tc.narrow(combined, tc.TaskConstraints(reason=b.reason, disallowed_callees=("writing",)))
    assert again.reason == combined.reason
    assert again.disallowed_callees == ("data", "writing")


def test_restored_branch_adopts_a_tighter_parent_without_erasing_local_limits(tmp_path):
    tc = task_constraints
    parent = State(run_id="parent", node_type="_orchestrator", root=tmp_path / "p")
    child = State(run_id="child", node_type="analysis", root=tmp_path / "c")
    original = tc.save(parent, tc.TaskConstraints(external_retrieval=False, reason="Offline"))
    task = tc.TaskConstraints(new_experiment_execution=False, reason="Use existing runs")
    accepted = {"task_constraints": tc.narrow(original, task).to_dict()}
    tc.bind_from_inputs(child, accepted, parent_state=parent)
    tc.save(parent, tc.TaskConstraints(reason="Sources already prepared", disallowed_callees=("data",)))
    snapshots = []
    for _ in range(5):
        restored = State(run_id="child", node_type="analysis", root=tmp_path / "c")
        current = tc.bind_from_inputs(restored, accepted, parent_state=parent)
        assert not current.external_retrieval and not current.new_experiment_execution
        assert "data" in current.effective_disallowed_callees()
        assert "Use existing runs" in current.reason and "Sources already prepared" in current.reason
        snapshots.append(current.to_dict())
    assert all(snapshot == snapshots[0] for snapshot in snapshots)


def test_old_outgoing_orders_are_not_root_instructions_on_resume(tmp_path):
    import json

    reason = "copied from another task; " * 4096
    saved = task_constraints.TaskConstraints(
        source="run_node.task_constraints", reason=reason,
        external_retrieval=False, new_experiment_execution=False,
        disallowed_callees=("data",),
    ).to_dict()
    path = tmp_path / "task_constraints.json"
    path.write_text(json.dumps(saved))
    root = State(run_id="old", node_type="_orchestrator", root=tmp_path)
    root.hook_state["node_inputs"] = {"task_constraints": {"reason": "keep; all counterexamples"}}
    for from_memory in (False, True):
        if from_memory:
            root.hook_state["_task_constraints"] = saved
        recovered = task_constraints.load(root)
        assert recovered.reason == "keep; all counterexamples"
        assert not recovered.external_retrieval and not recovered.external_download
        assert not recovered.new_experiment_execution
        assert set(recovered.effective_disallowed_callees()) == {"data", "experiment"}
        order = task_constraints.narrow(recovered, task_constraints.TaskConstraints(reason="verify"))
        assert order.reason == "keep; all counterexamples; verify"
    assert json.loads(path.read_text()) == saved
    child = State(run_id="child", node_type="writing", root=tmp_path)
    assert task_constraints.load(child).reason == reason
