import json

import pytest

from core.cancellation import current_state, request
from core.state import State
from core.tool_registry import execute
from nodes.writing import author_projects, work_owner
from nodes.writing.tests.test_complete_work_owner_loop import parent_and_inputs, response
from shared.tools.run_node import _run_node_tool


@pytest.mark.asyncio
async def test_unfiltered_discovery_and_dispatch_recover_the_original_unregistered_author(
    tmp_path, monkeypatch
):
    parent, inputs, _ = parent_and_inputs(tmp_path)
    source = parent.project_worktree / "sources/original"
    source.mkdir()
    (source / "main.tex").write_text(r"\documentclass{article}\begin{document}Original.\end{document}")
    calls = []

    class Author:
        model = "recorded-project-selection"

        async def chat(self, messages, **kwargs):
            child = current_state()
            calls.append((child.run_id, child.execution.id, child.hook_state["node_inputs"]))
            if len(calls) == 1:
                return response(
                    "configure_manuscript_project",
                    {"source_path": str(source), "destination": "revision", "main_tex": "main.tex"},
                )
            request(child, reason="Pause this test execution", requested_by="user_stop:fixture")
            return response(text="Stopped.")

    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kw: Author())
    first = await _run_node_tool(parent, "writing", node_inputs=inputs)
    assert first["status"] == "cancelled"
    old = calls[0][0]
    assert not parent.list_artifacts("manuscript")
    discovery = await execute("list_artifacts", parent)
    assert discovery["writing_authors"] == [
        {
            "author_run_id": old,
            "active": False,
            "working_root": "paper/revision",
            "main_tex": "main.tex",
            "task_identity": {},
        }
    ]
    before = set(parent.root.parent.glob("*/writing_owner.json"))
    new = {
        "task": "Recheck the derived paragraph before registration.",
        "writing_work": {
            "scope": "complete_manuscript",
            "material_paths": ["paper/revision", "sources/original"],
        },
    }
    result = await _run_node_tool(parent, "writing", node_inputs=new)
    assert result["status"] == "cancelled" and len(calls) == 3
    assert calls[-1][0] == old and calls[-1][1] != calls[0][1]
    assert calls[-1][2]["writing_revision_delta"]["task"] == new["task"]
    assert set(parent.root.parent.glob("*/writing_owner.json")) == before


def record_author(
    parent,
    directory,
    *,
    project=None,
    session=None,
    contract=None,
    scope="complete_manuscript",
    working="paper/revision",
    success=True,
    use_transcript=False,
):
    child = State(
        node_type="writing",
        run_id=directory,
        root=parent.root.parent / directory,
        project_id=project or parent.project_id,
        session_id=session or parent.session_id,
        project_worktree=parent.project_worktree,
        project_root=parent.project_root,
        task_instance_uuid=contract,
        task_contract_digest=contract,
    )
    child.root.mkdir(exist_ok=True)
    child.append_transcript("run_start", node_type="writing", parent_run_id=parent.run_id)
    work_owner.accept_owner(child, {"writing_work": {"scope": scope, "material_paths": ["sources/original"]}})
    raw = json.dumps(
        {"status": "success" if success else "error", "working_root": working, "main_tex": "main.tex"}
    )
    if use_transcript:
        child.append_transcript("tool_result", name="configure_manuscript_project", content=raw)
    else:
        (child.root / "tool_results.jsonl").write_text(
            json.dumps(
                {
                    "key": "configure_manuscript_project|{}",
                    "turn": 2,
                    "tool_call_id": "configure-" + directory,
                    "content": raw,
                }
            )
            + "\n"
        )
    return child


@pytest.mark.asyncio
async def test_project_path_is_evidence_while_uploaded_inputs_or_another_session_are_not(
    tmp_path, monkeypatch
):
    parent, _, _ = parent_and_inputs(tmp_path)
    path = parent.project_worktree / "paper/revision"
    path.mkdir()
    (path / "main.tex").write_text("Current.")
    record_author(parent, "other-session", session="different")
    record_author(parent, "other-project", project="different")
    record_author(parent, "read-only", scope="read_only")
    record_author(parent, "failed-config", success=False)
    first = record_author(parent, "original", use_transcript=True)

    def selecting(*paths, scope="complete_manuscript"):
        return {"writing_work": {"scope": scope, "material_paths": list(paths)}}

    choose = author_projects.selected_author
    exact = selecting(str(path), "sources")
    assert choose(parent, exact, None, None) == ("original", None)
    assert choose(parent, selecting("sources"), None, None) == (None, None)
    assert choose(parent, selecting("paper/revision/main.tex"), None, None) == (None, None)
    assert choose(parent, selecting(str(path), scope="read_only"), None, None) == (None, None)
    assert choose(parent, exact, "fresh", None) == ("fresh", None)
    record_author(parent, "second", contract="other-task")
    assert choose(parent, exact, None, None)[1]["error_code"] == "writing_author_selection_required"
    assert choose(
        parent, exact, None, {"task_instance_uuid": "other-task", "task_contract_digest": "other-task"}
    ) == ("second", None)
    assert (
        choose(parent, exact, None, {"task_instance_uuid": "unrelated"})[1]["error_code"]
        == "resume_task_identity_mismatch"
    )
    assert choose(parent, exact, "original", None) == ("original", None)
    assert choose(parent, exact, "other-session", None)[1]["error_code"] == "writing_author_project_mismatch"
    monkeypatch.setattr("shared.tools.run_node.run_has_live_executor", lambda run: run == first.run_id)
    assert choose(parent, exact, "fresh", None)[1]["error_code"] == "fresh_target_still_running"


def test_incremental_receipt_keeps_last_success_and_waits_for_a_complete_line(tmp_path):
    parent, _, _ = parent_and_inputs(tmp_path)
    for name in ("old", "new"):
        folder = parent.project_worktree / "paper" / name
        folder.mkdir()
        (folder / "main.tex").write_text("Working file.")
    author = record_author(parent, "original", working="paper/old")
    journal = author.root / "tool_results.jsonl"

    def selected():
        return author_projects.author_options(parent)[0]["working_root"]

    assert selected() == "paper/old"

    def append(status, *, complete):
        row = {
            "key": "configure_manuscript_project|{}",
            "turn": 3,
            "tool_call_id": "next",
            "content": json.dumps({"status": status, "working_root": "paper/new", "main_tex": "main.tex"}),
        }
        with journal.open("ab") as out:
            out.write(json.dumps(row).encode() + (b"\n" if complete else b""))

    append("needs_selection", complete=True)
    assert selected() == "paper/old"
    append("success", complete=False)
    assert selected() == "paper/old"
    with journal.open("ab") as out:
        out.write(b"\n")
    assert selected() == "paper/new"
