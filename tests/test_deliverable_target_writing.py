"""Regression tests for #1528: core + Writing deliverable_target propagation and scope."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from core.research_situation import ResearchSituation, render_situation_facts
from core.state import State
from nodes.writing.author_projects import author_options, selected_author
from nodes.writing.work_owner import (
    direct_session_assignment,
)


def test_research_situation_renders_deliverable_target():
    situation = ResearchSituation(
        goal="Investigate agentic memory",
        closure=None,
        evidence=SimpleNamespace(observed=False),
        research_state_path=None,
        research_state_verdict=None,
        deliverable_target={
            "kind": "research_paper",
            "source": "user",
            "target_venue": "TMLR",
            "language": "en",
        },
    )
    rendered = "\n".join(render_situation_facts(situation))
    assert "完整研究论文" in rendered
    assert "Writing" not in rendered
    assert "TMLR" in rendered


def test_project_goal_and_current_author_assignment_are_independent(tmp_path: Path, monkeypatch):
    state = State(run_id="orch-1", node_type="_orchestrator", root=tmp_path, session_id="sess-1")
    state.hook_state["deliverable_target"] = {
        "kind": "research_paper",
        "source": "user",
        "target_venue": "NeurIPS",
        "language": "en",
    }
    monkeypatch.setattr(
        "nodes.writing.work_owner._human_requests",
        lambda _s: [
            {
                "source": "session_request",
                "session_id": "sess-1",
                "index": 1,
                "text": "Investigate agentic memory and produce a full NeurIPS paper.",
                "text_sha256": "abc123",
            }
        ],
    )
    temporary = direct_session_assignment(state, {"task": "Give me a short brief."})
    assert temporary["deliverable_target"]["kind"] == "research_paper"
    assert "writing_work" not in temporary
    assert temporary["task"] == "Give me a short brief."
    paper = direct_session_assignment(state, {"complete_manuscript": True, "task": "Coordinate writing."})
    assert paper["writing_work"]["scope"] == "complete_manuscript"
    assert paper["task"] == "Investigate agentic memory and produce a full NeurIPS paper."
    assert paper["coordinator_handoff"]["instructions"] == "Coordinate writing."
    edit = direct_session_assignment(state, {"edit_target": "paper/project/main.tex"})
    assert edit["writing_work"]["edit_target"] == "paper/project/main.tex"
    assert "scope" not in edit["writing_work"]


def test_author_projects_scope_continuity_covers_both_manuscript_and_standalone(tmp_path: Path):
    parent = SimpleNamespace(
        root=tmp_path,
        project_worktree=tmp_path,
        run_id="orch-1",
        node_type="_orchestrator",
        project_id="proj-1",
        session_id="sess-1",
        hook_state={},
        list_artifacts=lambda *a, **kw: [],
        read_artifact=lambda *a, **kw: None,
    )
    assert isinstance(author_options(parent), list)
    assert selected_author(
        parent,
        {"writing_work": {"scope": "complete_manuscript", "brief_source": "session_request"}},
        requested=None,
        identity="id-1",
    ) == (None, None)
    assert selected_author(
        parent,
        {"writing_work": {"scope": "standalone_document", "brief_source": "session_request"}},
        requested=None,
        identity="id-2",
    ) == (None, None)
