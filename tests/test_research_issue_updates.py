"""The Analysis state carries persistent questions and revisitable lines of inquiry."""

import copy

import pytest

from core import research_issues
from core.continuous_research import MODE
from core.research_state_reader import HEAD_STEM
from core.state import State
from core.tool_registry import execute
from nodes.analysis.tools.research_state import _read_research_state, _update_research_state
from tests import test_planned_task_proposals
from tests.test_study_feedback import _run

project = test_planned_task_proposals.project

GAP = dict(
    id="G1",
    question="What happens at the boundary?",
    claim="The limit is uniform.",
    role="critical",
    question_id="H2",
)
HYPOTHESES = [{"id": "H2", "status": "active"}]
IDEA = dict(id="D1", question="Could the boundary effect be the interesting result?")


@pytest.fixture
def author(tmp_path):
    state = State.new("analysis", tmp_path / "runs", session_id="S")
    state.hook_state["continuous_research_context"] = True
    return state


@pytest.mark.asyncio
async def test_sparse_changes_and_reactivation_preserve_late_review_identity(author):
    original = await _update_research_state(
        author,
        verdict="continue",
        hypotheses=HYPOTHESES,
        issue_updates=[GAP],
        direction_updates=[IDEA],
        gaps=["Legacy note"],
    )
    assert original["issue_ids"] == ["G1"]
    before = research_issues.current(author)
    assert before["directions"][0]["status"] == "idea"
    first = research_issues.fingerprint(before["issues"][0])

    await _update_research_state(
        author,
        verdict="pivot",
        change_reason="Isolate boundary effects",
        direction_updates=[{"id": "D1", "status": "paused", "reason": "Requires new data"}],
        issue_updates=[
            {"id": "G1", "why_it_matters": "Affects the entire proof"},
            {**GAP, "id": "G2", "question": "Is the convergence rate reliable?"},
        ],
    )
    moved = await _update_research_state(
        author,
        verdict="continue",
        direction_updates=[
            {"id": "D1", "status": "exploring", "reason": "Data located"},
            {"id": "D2", "question": "Try an alternative derivation", "status": "active"},
        ],
    )
    assert moved["direction_ids"] == ["D1", "D2"]
    assert moved["issue_ids"] == ["G1", "G2"]
    await _update_research_state(author, verdict="ready_candidate", issue_updates=[])
    now = await _read_research_state(author)
    issue, sibling = now["research_issues"]
    assert first == research_issues.fingerprint(issue) != research_issues.fingerprint(sibling)
    assert now["gaps"] == ["Legacy note"]
    assert issue["why_it_matters"] == "Affects the entire proof"
    assert issue["question"] in now["content"] and IDEA["question"] in now["content"]
    assert now["research_directions"][0]["reason"] == "Data located"
    old = await _read_research_state(author, version=1)
    assert old["gaps"] == ["Legacy note"]
    assert old["research_issues"] == before["issues"]
    paused = await _read_research_state(author, version=2)
    assert paused["research_directions"][0]["status"] == "paused"
    assert now["research_directions"][0]["status"] == "exploring"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [
        {"issue_updates": [dict(id="G1", role="open")]},
        {"issue_updates": [dict(id="G1", question="Much easier question")]},
        {"issue_updates": [dict(id="G1", claim="Different claim")]},
        {"issue_updates": [dict(id="G1", status="resolved")]},
        {"issue_updates": [dict(id="G1", working_study_scope="not mine")]},
        {"issue_updates": [dict(GAP, id="G2", question_id="H42")]},
        {"issue_updates": [GAP, GAP]},
        {"issue_updates": [{"id": "G2"}]},
        {"direction_updates": [{"id": "D1", "status": "end_project"}]},
        {"direction_updates": [{"id": "D1", "question": "Different question"}]},
        {"direction_updates": ["D2"]},
    ],
)
async def test_rejected_updates_are_atomic(author, invalid):
    await _update_research_state(
        author,
        verdict="continue",
        hypotheses=HYPOTHESES,
        issue_updates=[GAP],
        direction_updates=[IDEA],
    )
    before = research_issues.current(author)
    bad = await _update_research_state(author, verdict="continue", **invalid)
    assert bad["status"] == "error"
    assert research_issues.current(author) == before


@pytest.mark.asyncio
async def test_history_isolation_restart_and_noncontinuous_compatibility(project):
    owner, _ = project
    owner.session_id = "A"
    author = _run(owner, "analysis")
    author.hook_state["continuous_research_context"] = True
    result = await execute(
        "update_research_state",
        author,
        verdict="continue",
        hypotheses=HYPOTHESES,
        issue_updates=[GAP],
    )
    assert result["status"] == "success", result
    original = research_issues.current(owner)
    assert original["version"] == 1
    other = _run(owner, "analysis", session="B")
    other.hook_state["autonomy_mode"] = MODE
    assert (await _read_research_state(other))["exists"] is False
    assert not (await _read_research_state(other, version=1)).get("research_issues")
    saved = await _update_research_state(
        other, verdict="continue", hypotheses=HYPOTHESES, issue_updates=[GAP]
    )
    assert saved["version"] == 2 and saved["parent_version"] is None
    second = research_issues.current(other)
    assert research_issues.fingerprint(original["issues"][0]) != research_issues.fingerprint(
        second["issues"][0]
    )
    assert research_issues.current(owner) == original

    reopened = _run(owner, "analysis")
    reopened.hook_state["autonomy_mode"] = "unattended"
    bad = await _update_research_state(reopened, verdict="continue", issue_updates=[GAP])
    assert bad["status"] == "error"
    legacy = await _update_research_state(reopened, verdict="continue")
    assert legacy["version"] == 3
    assert "research_issues" not in (await _read_research_state(reopened))
    reopened.hook_state["autonomy_mode"] = MODE
    assert research_issues.current(reopened) == original
    recent = await _read_research_state(reopened)
    assert recent["available_versions"] == [1, 3]
    assert recent["research_issues"] == original["issues"]
    inherited = await _update_research_state(reopened, verdict="continue")
    assert inherited["issue_ids"] == ["G1"]
    assert research_issues.current(other) == second


@pytest.mark.asyncio
async def test_immutable_protocol_selection_and_explicit_promotion(author):
    protocol = author.save_artifact("pre_registration", "q", "### H2 Boundary test")
    frozen = author.mark_frozen(protocol["id"])
    selector = {
        "artifact_id": protocol["id"],
        "version": frozen["version"],
        "sha256": frozen["content_hash"],
    }
    saved = await _update_research_state(
        author,
        verdict="continue",
        hypotheses=HYPOTHESES,
        protocol_version=selector,
        issue_updates=[dict(GAP, role="open")],
    )
    assert saved["status"] == "success"
    first = research_issues.current(author)["issues"][0]
    assert first["protocol_version"] == selector
    await _update_research_state(
        author, verdict="continue", issue_updates=[dict(id="G1", role="critical")]
    )
    second = research_issues.current(author)["issues"][0]
    assert research_issues.fingerprint(first) != research_issues.fingerprint(second)
    assert second["protocol_version"] == selector


@pytest.mark.asyncio
async def test_malformed_or_foreign_catalog_cannot_become_an_empty_review(author):
    await _update_research_state(
        author, verdict="continue", hypotheses=HYPOTHESES, issue_updates=[GAP]
    )
    original = author.read_artifact(HEAD_STEM)
    broken = copy.deepcopy(original)
    broken["metadata"]["research_issues"][0].pop("role")
    with pytest.raises(ValueError):
        research_issues.current(author, versions=[(1, broken)])
    broken = copy.deepcopy(original)
    broken["provenance"]["by_node_type"] = "experiment"
    with pytest.raises(ValueError):
        research_issues.current(author, versions=[(1, broken)])


@pytest.mark.asyncio
async def test_interleaved_scopes_keep_original_frozen_protocol(project):
    owner, _ = project
    author = _run(owner, "analysis", session="A")
    author.hook_state["continuous_research_context"] = True
    prereg = author.save_artifact("pre_registration", "registered", "### H2 Boundary test")
    frozen = author.mark_frozen(prereg["id"])
    selector = {
        "artifact_id": prereg["id"],
        "version": frozen["version"],
        "sha256": frozen["content_hash"],
    }
    first = await _update_research_state(
        author,
        verdict="continue",
        protocol_version=selector,
        hypotheses=HYPOTHESES,
        issue_updates=[GAP],
    )
    assert first["status"] == "success"
    other = _run(owner, "analysis", session="B")
    other.hook_state["continuous_research_context"] = True
    second = await _update_research_state(
        other,
        verdict="continue",
        hypotheses=[{"id": "H3", "status": "active"}],
    )
    assert second["status"] == "success"
    resumed = _run(owner, "analysis", session="A")
    resumed.hook_state["continuous_research_context"] = True
    invalid = await _update_research_state(resumed, verdict="continue", hypotheses=[])
    assert invalid["status"] == "error"
    assert any("H2" in issue for issue in invalid["problems"])
    valid = await _update_research_state(resumed, verdict="continue", direction_updates=[IDEA])
    assert valid["version"] == 3
    assert valid["parent_version"] == first["version"]
    assert research_issues.current(resumed)["protocol_version"] == selector
    assert (await _read_research_state(resumed))["hypotheses"] == HYPOTHESES
