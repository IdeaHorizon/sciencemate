"""Completed sampling and the project's most recent research judgment have independent lifecycles."""
import json
from types import SimpleNamespace

from core import obligations, run_history
from core.ledger import iter_heads, write_record
from core.project_workspace import _NODE_WORKSPACES


def test_completed_sampling_after_state_is_not_a_run_dependency(tmp_path):
    project = tmp_path / "project"
    (project / _NODE_WORKSPACES["analysis"]).mkdir(parents=True)
    write_record(
        project, artifact_type="research_state", name="research_state",
        directory=_NODE_WORKSPACES["analysis"], content="The null hypothesis remains plausible.",
        metadata={"version": 1, "completed_experiments": []}, produced_by_node_type="analysis",
        produced_by_run_id="initial-analysis", created_at="2026-01-01T00:00:00+00:00",
    )
    experiment = tmp_path / "runs" / "completed-sampling"
    experiment.mkdir(parents=True)
    (experiment / "summary.json").write_text(json.dumps({
        "node_type": "experiment", "status": "completed", "project_id": "p",
    }))
    state = SimpleNamespace(project_worktree=project, project_id="p", run_id="current",
                            node_type="_orchestrator", root=experiment.parent / "current")
    assert [r.run_id for r in run_history.load_runs(state.root.parent, project_id="p")] == [experiment.name]
    assert not obligations.blocking(obligations.collect(state))
    assert [h.version for h in iter_heads(project, artifact_type="research_state")] == [1]
