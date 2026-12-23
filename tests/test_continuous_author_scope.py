"""A new commission must check the effective author scope before entering the writer."""

import json

import pytest

from nodes.writing import work_owner
from shared.tools.run_node import _run_node_tool
from tests import test_research_issue_review as evidence
from tests.test_study_feedback import _run

project = evidence.project
owner = evidence.owner


def _existing_author(owner, scope="complete_manuscript"):
    child = _run(owner, "writing")
    child.append_transcript(
        "run_start", node_type="writing", parent_run_id=owner.run_id, session_id=owner.session_id
    )
    work_owner.accept_owner(child, {"writing_work": {"scope": scope}})
    manuscript = owner.project_worktree / "paper" / "main.tex"
    manuscript.parent.mkdir(exist_ok=True)
    manuscript.write_text("Draft.")
    child.append_transcript(
        "tool_result",
        name="configure_manuscript_project",
        content=json.dumps(dict(status="success", working_root="paper", main_tex="main.tex")),
    )
    return child


@pytest.fixture
def dispatch(owner, monkeypatch):
    owner.hook_state["_callable_nodes"].extend(["writing", "_reviewer"])

    async def capture(state, node, inputs, harness, note, kwargs, *args):
        return dict(
            status="reached child", node=node, inputs=inputs, resume=kwargs.get("resume_run_id")
        )

    monkeypatch.setattr("shared.tools.run_node._run_child_dispatch", capture)
    return owner


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inputs, read_only",
    [
        ({"writing_work": {"scope": "complete_manuscript", "requested_outputs": ["pdf"]}}, True),
        ({"complete_manuscript": True}, True),
        ({"mode": "reader_edition"}, False),
        ({"mode": "reader_edition", "writing_work": {"scope": "unknown"}}, False),
    ],
)
async def test_unknown_editor_or_protected_sources_do_not_exempt_an_article(
    dispatch, inputs, read_only
):
    await evidence.setup_issues(dispatch)
    refusal = await _run_node_tool(
        dispatch, "writing", node_inputs=inputs, task="Prepare an article.", read_only=read_only
    )
    assert refusal.get("error_code") == "unresolved_research_evidence", refusal
    assert refusal["child_started"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("auto", [False, True])
async def test_resumed_author_keeps_actual_task_even_when_delta_is_an_edit(dispatch, auto):
    await evidence.setup_issues(dispatch)
    author = _existing_author(dispatch)
    inputs = dict(
        mode="reader_edition", writing_work=dict(scope="focused_edit", edit_target="paper/main.tex")
    )

    async def commission():
        return await _run_node_tool(
            dispatch,
            "writing",
            task="Check the title.",
            node_inputs=inputs,
            resume_run_id=None if auto else author.run_id,
        )

    first = await commission()
    assert first.get("error_code") == "unresolved_research_evidence", first
    _, analysis = await evidence.submit(dispatch, evidence.payload(evidence.judgment()))
    resumed = await commission()
    assert resumed.get("resume") == author.run_id, resumed
    assert analysis["returned_assessment"] in resumed["inputs"]["scientific_assessment_refs"]
    (dispatch.project_worktree / evidence.PROOF).write_text("Corrected measurement.")
    changed = await commission()
    assert changed.get("error_code") == "unresolved_research_evidence", changed


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["focused_edit", "standalone_document", "read_only"])
async def test_narrow_work_continues_even_with_a_critical_gap(dispatch, scope):
    await evidence.setup_issues(dispatch)
    inputs = dict(mode="reader_edition", writing_work={"scope": scope})
    outcome = await _run_node_tool(
        dispatch,
        "writing",
        task="Check a heading.",
        node_inputs=inputs,
        read_only=scope == "read_only",
    )
    assert outcome.get("status") == "reached child", outcome
    previous = _existing_author(dispatch, scope)
    outcome = await _run_node_tool(
        dispatch, "writing", task="Continue the edit.", resume_run_id=previous.run_id
    )
    assert outcome.get("resume") == previous.run_id, outcome


@pytest.mark.asyncio
async def test_inspection_peer_review_and_ordinary_editing_remain_available(dispatch):
    await evidence.setup_issues(dispatch)
    for node in ("writing", "_reviewer"):
        actual = await _run_node_tool(
            dispatch,
            node,
            task="Review the available evidence.",
            read_only=True,
            node_inputs={"review_target": evidence.PROOF} if node == "_reviewer" else {},
        )
        assert actual.get("status") == "reached child", actual
    dispatch.hook_state["autonomy_mode"] = "unattended"
    ordinary = await _run_node_tool(
        dispatch, "writing", task="Read.", node_inputs={"mode": "reader_edition"}
    )
    assert ordinary.get("status") == "reached child", ordinary


@pytest.mark.asyncio
async def test_protected_inputs_do_not_downgrade_a_returning_author_or_hide_a_broken_owner(
    dispatch,
):
    await evidence.setup_issues(dispatch)
    author = _existing_author(dispatch)

    async def inspect():
        return await _run_node_tool(
            dispatch,
            "writing",
            task="Read the last draft.",
            read_only=True,
            resume_run_id=author.run_id,
            node_inputs={"writing_work": {"scope": "read_only"}},
        )

    assert (await inspect()).get("error_code") == "unresolved_research_evidence"
    (author.root / "writing_owner.json").write_text("{}")
    assert (await inspect()).get("error_code") == "writing_scope_unavailable"
