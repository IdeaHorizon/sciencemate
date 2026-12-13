"""Regression tests for #1383 Items A, B, E, F, G."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import chat as runtime
from core import pause_driver, project_workspace, run_history, sandbox
from core.state import State
from core.tool_registry import ToolDefinition, _schema_value_violations
from nodes.experiment.tools import sediment


def test_item_a_non_interactive_pause_raises_instead_of_blocking_stdin():
    chat_state = runtime.ChatState()
    chat_state.non_interactive = True
    pe = SimpleNamespace(
        question="Which direction should we study?",
        metadata={pause_driver.NEEDS_A_PERSON_KEY: "Only the user can pick a topic"},
        options=[],
    )
    with pytest.raises(pause_driver.NonInteractiveHumanInputRequired):
        asyncio.run(runtime._ask_pause_via_queue(pe, chat_state))


def test_item_e_run_history_and_progress_fingerprint_isolate_projects(tmp_path: Path):
    # Create two project runs and one anonymous in-flight run in a shared base_dir.
    base = tmp_path / "runs"
    base.mkdir()
    for rid, pid, has_summary in (
        ("20260101_000001_a", "proj-A", False),
        ("20260101_000002_b", "proj-B", False),
        ("20260101_000003_anon", None, False),
        ("20260101_000004_b_done", "proj-B", True),
    ):
        d = base / rid
        d.mkdir()
        (d / "transcript.jsonl").write_text(
            json.dumps({"event": "run_start", "run_id": rid, "node_type": "experiment", "project_id": pid}) + "\n",
            encoding="utf-8",
        )
        if has_summary:
            (d / "summary.json").write_text(
                json.dumps({"run_id": rid, "node_type": "experiment", "project_id": pid, "status": "completed"}),
                encoding="utf-8",
            )

    # load_runs scoped to proj-A MUST NOT leak proj-B or project_id=None in-flight runs!
    a_runs = run_history.load_runs(base, project_id="proj-A", include_in_flight=True)
    assert [r.run_id for r in a_runs] == ["20260101_000001_a"]

    # orphaned_runs scoped to proj-A MUST NOT leak proj-B or anon orphans!
    a_orphans = run_history.orphaned_runs(base, "orch-A", project_id="proj-A")
    assert [r.run_id for r in a_orphans] == ["20260101_000001_a"]

    # _continuous_progress_fingerprint for proj-A must NOT change when proj-B writes a summary.json!
    state_a = State(run_id="orch-A", node_type="_orchestrator", root=base / "orch-A", project_id="proj-A")
    fp1 = runtime._continuous_progress_fingerprint(state_a)
    (base / "20260101_000005_b_new").mkdir()
    (base / "20260101_000005_b_new" / "summary.json").write_text(
        json.dumps({"run_id": "20260101_000005_b_new", "project_id": "proj-B", "status": "completed"}),
        encoding="utf-8",
    )
    fp2 = runtime._continuous_progress_fingerprint(state_a)
    assert fp1 == fp2


def test_item_f_erofs_explanation_and_cli_workdir_writable_root(tmp_path: Path):
    workdir = (tmp_path / "custom_workdir").resolve()
    workdir.mkdir()
    state = State(run_id="r1", node_type="experiment", root=tmp_path / "run_state")
    state.hook_state["_cli_workdir"] = str(workdir)

    note = project_workspace.explain_permission_denied(state, "OSError: [Errno 30] Read-only file system: '/out.csv'")
    assert note is not None
    assert "EROFS" in note or "errno 30" in note

    writable, _readonly = sandbox._work_roots(state)
    assert any(workdir == w or workdir.is_relative_to(w) for w in writable)


def test_item_g_one_of_validation_and_sediment_optional_hypothesis_id(tmp_path: Path):
    schema = {
        "type": "object",
        "properties": {
            "artifact_id": {"type": "string"},
            "path": {"type": "string"},
        },
        "oneOf": [
            {"required": ["artifact_id"]},
            {"required": ["path"]},
        ],
    }
    assert _schema_value_violations(schema, {"artifact_id": "a1"}) == []
    assert _schema_value_violations(schema, {"path": "x.txt"}) == []
    assert _schema_value_violations(schema, {}) != []
    assert _schema_value_violations(schema, {"artifact_id": "a1", "path": "x.txt"}) != []

    # _assess_verdict_transition can be called without hypothesis_id (no TypeError!).
    state = State(run_id="exp-1", node_type="experiment", root=tmp_path)
    res = asyncio.run(
        sediment._assess_verdict_transition(
            state,
            claim_id="missing-claim",
            new_status="validated",
            reasoning="test",
        )
    )
    assert res["status"] == "success"
    assert res["admissible"] is False
