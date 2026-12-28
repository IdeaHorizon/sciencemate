"""Exercise the production loop and receipts with a scripted provider, without a model API."""

from __future__ import annotations

import hashlib
import json

import pytest

from core import callee_policy, runtime_phase
from core.bootstrap import bootstrap, node_import_failures
from core.cancellation import current_state
from core.llm import LLMResponse
from core.loader import list_harnesses, load_harness
from core.side_effect_contract import promised_read_only
from core.state import State
from core.tool_registry import list_tools_for_node

MAIN = "paper/main.tex"
RESULTS = "paper/sections/results.tex"
SAMPLE = "sources/example.txt"
EVIDENCE = "sources/counts.csv"
FILES = {
    MAIN: (
        "\\documentclass{article}\n\\begin{document}\n"
        "It is worth noting that this is a pilot study.\n"
        "\\input{sections/results}\n\\end{document}\n"
    ),
    RESULTS: "The response rose in 3 runs. One run showed no change.\n",
}
PLAN = {"diagnosis": "The opening buries the pilot design.", "plan": "Lead with the design."}
EDIT = {"path": MAIN, "before": "It is worth noting that this", "after": "This"}
REVISED = "In 3 runs the response rose. One run showed no change.\n"
SUBMIT = {
    "edits": ["Cut the preamble to the opening sentence.", "Put the count first in Results."],
    "questions": ["Results gives no measurement error. Can its magnitude be checked?"],
}
PUBLICATION = {
    "layout": {"page": 1, "note": "PILOT_LAYOUT_OBSERVATION"},
    "sources": [EVIDENCE],
}
ACTION = {
    "owner": "analysis",
    "location": "Results, response counts",
    "problem": "The unchanged run may be within measurement error.",
    "request": "Check the resolution of the measurements against the recorded changes.",
}
REVIEW = {
    "contribution": "This pilot describes response directions under the tested conditions.",
    "argument": "Keep the unchanged run beside the three increases to qualify the main result.",
    "displays": "One comparison fits in the Results paragraph. Page legibility is unverified.",
    "evidence": "The counts alone do not establish a threshold for detecting a change.",
    "actions": [ACTION],
}
TOOLS = {"editor_plan", "editor_read", "editor_edit", "editor_submit"}


def inputs():
    return {
        "task": "Keep this pilot report brief.",
        "editing": {
            "revision": "version-a",
            "mode": "substantive",
            "entry": MAIN,
            "files": dict(FILES),
            "samples": {SAMPLE: "STYLE_FRAGMENT"},
            "evidence": {EVIDENCE: "OBSERVATION_TABLE"},
        },
    }


def test_editor_tools_stay_private():
    bootstrap()
    assert "editor" in list_harnesses() and not node_import_failures("editor")
    harness = load_harness("editor")
    assert harness.is_service and not harness.callable_nodes
    available = list_tools_for_node("editor", harness.tools)
    assert {tool.name for tool in available} == TOOLS | {"read_tool_result"}
    assert not list_tools_for_node("writing", list(TOOLS))
    for tool in available:
        if tool.name in TOOLS:
            assert tool.allowed_node_types == ["editor"]
            assert tool.workspace_access == "none"


class EditorScript:
    model = "scripted-independent-editor"

    def __init__(self, submit, publication):
        self.turns = 0
        self.submit = submit
        self.publication = publication

    async def chat(self, messages, tools, **kwargs):
        child = current_state()
        assert child.node_type == "editor" and promised_read_only(child)
        assert {tool["function"]["name"] for tool in tools} == TOOLS | {"read_tool_result"}
        self.turns += 1
        visible = "\n".join(message.content or "" for message in messages)
        assert "Keep this pilot report brief" in visible
        assert visible.count("It is worth noting that this") == 1
        assert "One run showed no change." in visible
        assert ("PILOT_LAYOUT_OBSERVATION" in visible) == (self.publication and self.turns > 1)
        if self.turns == 1:
            assert "STYLE_FRAGMENT" not in visible and "OBSERVATION_TABLE" not in visible
            calls = [("editor_plan", PLAN)]
        elif not self.submit:
            assert self.turns <= 3
            return LLMResponse("I reviewed the article.", [], "stop", {})
        else:
            assert self.turns == 2, [m.content for m in messages if m.role == "tool"]
            assert "STYLE_FRAGMENT" in visible and "OBSERVATION_TABLE" in visible
            submit = {**SUBMIT, "publication_review": REVIEW} if self.publication else SUBMIT
            calls = [
                ("editor_edit", EDIT),
                ("editor_edit", {"path": RESULTS, "text": REVISED}),
                ("editor_submit", submit),
            ]
        return LLMResponse(
            content="",
            tool_calls=[
                {
                    "id": f"call-{self.turns}-{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for i, (name, args) in enumerate(calls)
            ],
            finish_reason="tool_calls",
            usage={},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("submit,publication", [(True, False), (True, True), (False, False)])
async def test_private_handoff_requires_real_submission(tmp_path, monkeypatch, submit, publication):
    bootstrap()
    parent = State.new("writing", tmp_path / "runs")
    callee_policy.bind(parent, load_harness("writing"))
    subject = parent.save_artifact("manuscript", "pilot", FILES[MAIN])
    saved = parent.read_artifact(subject["id"])
    identity = {
        "artifact_id": subject["id"],
        "version": saved["version"],
        "content_hash": saved["content_hash"],
    }
    assignment = inputs()
    if publication:
        assignment["editing"]["publication"] = PUBLICATION
    script = EditorScript(submit, publication)
    monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kw: script)
    result = await runtime_phase.dispatch_child(
        parent,
        phase_key="editor",
        request_identity="pilot",
        subject_identity=identity,
        node_type="editor",
        node_inputs=assignment,
        read_only=True,
    )
    run = parent.root.parent / result["child_run_id"]
    summary = json.loads((run / "summary.json").read_text())
    if not submit:
        assert script.turns == 3
        assert summary["node_task_outcome"]["outcome"] == "partial"
        assert summary["status"] == "incomplete"
        assert not (run / "editor_candidate.json").exists()
        return
    assert result["status"] == "success", result
    assert script.turns == 2
    receipt = json.loads((run / "editor_candidate.json").read_text())
    data = json.dumps(receipt, ensure_ascii=False, sort_keys=True).encode()
    assert (
        summary["final_text_preview"]
        == "editor_candidate_sha256=" + hashlib.sha256(data).hexdigest()
    )
    assert summary["node_task_outcome"]["outcome"] == "success"
    assert receipt == {
        **PLAN,
        **SUBMIT,
        **({"publication_review": REVIEW} if publication else {}),
        "revision": "version-a",
        "files": {MAIN: FILES[MAIN].replace(EDIT["before"], EDIT["after"]), RESULTS: REVISED},
    }
    assert parent.read_artifact(subject["id"])["content"] == FILES[MAIN]
    assert not (parent.root / "editor_candidate.json").exists()


def test_editor_binding_and_resume_leave_project_untouched(tmp_path):
    import subprocess

    from core.project_workspace import request_completion_checkpoint, working_directory
    from core.sandbox import model_path_is_writable

    project = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    pending = project / ".research/knowledge/unrelated.txt"
    pending.parent.mkdir(parents=True)
    pending.write_text("Pending project work")
    paper = project / MAIN
    paper.parent.mkdir()
    paper.write_text(FILES[MAIN])
    runs = tmp_path / "runs"
    state = State.new("editor", runs, project_worktree=project)
    reopened = State.reopen("editor", runs, state.run_id, project_worktree=project)
    for current in (state, reopened):
        assert current.project_worktree == project.resolve()
        assert current.workspace_relative_path is None and current.workspace_records_dir is None
        assert working_directory(current).is_relative_to(current.root)
        assert current.records_dir.is_relative_to(current.root)
        assert not model_path_is_writable(current, paper)
        assert request_completion_checkpoint(current, "completed") is None
        assert not current.transcript_path.exists()
    assert not (project / "runs").exists()
    assert pending.read_text() == "Pending project work" and paper.read_text() == FILES[MAIN]


@pytest.fixture
def context(tmp_path):
    from core.loop_hooks import HookContext

    bootstrap()
    state = State.new("editor", tmp_path)
    state.hook_state.update(node_inputs=inputs(), _current_turn=1)
    return HookContext(harness=load_harness("editor"), state=state, messages=[], turn=1)


@pytest.fixture
def private_session(context, monkeypatch):
    from nodes.editor import hooks

    monkeypatch.setattr(hooks, "_authorized", lambda _: True)
    return context


@pytest.mark.asyncio
async def test_direct_input_cannot_open_an_editor_session(context):
    from nodes.editor import hooks
    from nodes.editor.tools.manuscript import editor_read

    assert hooks._start(context) is None
    assert context.state.hook_state["_loop_terminal"]["status"] == "failed"
    assert (await editor_read(context.state))["status"] == "error"


@pytest.mark.asyncio
async def test_first_read_cannot_skip_pages_or_open_attachments_before_diagnosis(private_session):
    from core.llm import framework_notice_body
    from nodes.editor import hooks
    from nodes.editor.tools.manuscript import editor_edit, editor_plan, editor_read

    state = private_session.state
    packet = state.hook_state["node_inputs"]["editing"]
    packet["files"][RESULTS] += "有一组没有变化。\n" * 240
    packet["evidence"][EVIDENCE] += "数据\n" * 1000
    packet["truncated_materials"] = [EVIDENCE]
    state.hook_state["_ctx_window"] = 3000
    opening = json.loads(framework_notice_body(hooks._start(private_session)).split("\n", 1)[1])
    assert opening["next_offset"] and hooks._start(private_session) is None
    assert (await editor_read(state, source="samples"))["status"] == "error"
    assert (await editor_read(state, source="evidence"))["status"] == "error"
    assert (await editor_edit(state, **EDIT))["status"] == "error"
    assert (await editor_plan(state, **PLAN))["next_offset"] == opening["next_offset"]
    collected = list(opening["parts"])
    offset = opening["next_offset"]
    while offset is not None:
        part = await editor_read(state, offset=offset)
        collected.extend(part["parts"])
        offset = part["next_offset"]
    assert "".join(part["text"] for part in collected) == "".join(packet["files"].values())
    assert (await editor_plan(state, **PLAN))["status"] == "error"
    state.hook_state["_current_turn"] += 1
    preview = await editor_plan(state, **PLAN)
    assert preview["evidence"]["excerpt_only"] == [EVIDENCE]
    assert preview["samples"]["parts"][0]["text"] == "STYLE_FRAGMENT"
    offset = preview["evidence"]["next_offset"]
    more = await editor_read(state, source="evidence", path=EVIDENCE, offset=offset)
    assert more["parts"][0]["text"] == packet["evidence"][EVIDENCE][offset : more["next_offset"]]


@pytest.mark.asyncio
async def test_exact_match_and_guard_feedback_leave_candidate_repairable(private_session):
    from nodes.editor import hooks
    from nodes.editor.tools.manuscript import editor_edit, editor_plan, editor_read, editor_submit

    state = private_session.state
    handoff = state.root / "editor_candidate.json"
    hooks._start(private_session)
    await editor_plan(state, **PLAN)
    for path in ("../outside.tex", "/tmp/elsewhere.tex", SAMPLE, EVIDENCE):
        assert (await editor_read(state, path=path))["status"] == "error"
        assert (await editor_edit(state, path=path, text="Overwrite"))["status"] == "error"
    for before in ("rose twice", "run", ""):
        assert (await editor_edit(state, path=RESULTS, before=before, after="trial"))[
            "status"
        ] == "error"
    assert (await editor_submit(state, edits=[], questions=[]))["status"] == "error"
    assert not handoff.exists()
    state.hook_state["_current_turn"] += 1
    await editor_edit(state, path=RESULTS, before="3", after="4")
    assert (await editor_submit(state, **SUBMIT))["blocked"]
    assert not handoff.exists()
    original = await editor_read(state, source="manuscript", path=RESULTS)
    candidate = await editor_read(state, source="candidate", path=RESULTS)
    assert "3 runs" in original["parts"][0]["text"] and "4 runs" in candidate["parts"][0]["text"]
    await editor_edit(state, path=RESULTS, before="4", after="3")
    receipt = await editor_submit(state, edits=[], questions=SUBMIT["questions"])
    assert receipt["changed_files"] == []
    assert (await editor_edit(state, **EDIT))["status"] == "error"
    assert json.loads(handoff.read_text())["files"] == FILES


@pytest.mark.asyncio
async def test_changed_input_revision_cannot_reuse_draft(private_session):
    from nodes.editor import hooks
    from nodes.editor.tools.manuscript import editor_edit, editor_plan, editor_submit

    state = private_session.state
    hooks._start(private_session)
    await editor_plan(state, **PLAN)
    await editor_edit(state, **EDIT)
    assert (await editor_submit(state, edits=[], questions=[]))["status"] == "error"
    state.hook_state["node_inputs"]["editing"]["revision"] = "version-b"
    assert (await editor_submit(state, **SUBMIT))["status"] == "error"
    assert not (state.root / "editor_candidate.json").exists()
    hooks._start(private_session)
    assert state.hook_state["_loop_terminal"]["status"] == "failed"


@pytest.mark.asyncio
async def test_publication_paging_follows_initial_read(private_session):
    from nodes.editor import hooks
    from nodes.editor.tools.manuscript import editor_plan, editor_read

    state = private_session.state
    publication = {"figures": ["同版图注，比较组及单位。" * 500], **PUBLICATION}
    state.hook_state["node_inputs"]["editing"]["publication"] = publication
    opening = hooks._start(private_session)
    assert "同版图注" not in opening.content
    assert (await editor_read(state, source="publication"))["status"] == "error"
    plan = await editor_plan(state, **PLAN)
    assert plan["publication_review_required"]
    result = plan["publication"]
    assert result["available"] == list(publication) and result["next_offset"]
    collected = dict.fromkeys(publication, "")
    while True:
        for part in result["parts"]:
            assert len(collected[part["path"]]) == part["offset"]
            collected[part["path"]] += part["text"]
        if result["next_offset"] is None:
            break
        result = await editor_read(state, source="publication", offset=result["next_offset"])
    assert {name: json.loads(text) for name, text in collected.items()} == publication
    selected = await editor_read(state, source="publication", path="sources")
    assert json.loads(selected["parts"][0]["text"]) == [EVIDENCE]
    assert (await editor_read(state, source="publication", path=EVIDENCE))["status"] == "error"


@pytest.mark.asyncio
async def test_publication_review_required_even_when_retaining_text(private_session):
    from nodes.editor import hooks
    from nodes.editor.tools.manuscript import editor_plan, editor_submit

    state = private_session.state
    state.hook_state["node_inputs"]["editing"]["publication"] = {}
    hooks._start(private_session)
    await editor_plan(state, **PLAN)
    handoff = state.root / "editor_candidate.json"

    async def submit(review):
        return await editor_submit(state, edits=[], questions=[], publication_review=review)

    assert (await submit(REVIEW))["status"] == "error"  # Same batch as initial diagnosis.
    state.hook_state["_current_turn"] += 1
    for invalid in (
        None,
        {},
        {**REVIEW, "argument": " "},
        {**REVIEW, "evidence": None},
        {**REVIEW, "displays": False},
        {**REVIEW, "actions": "none"},
        {**REVIEW, "actions": [{**ACTION, "owner": "_reviewer"}]},
        {**REVIEW, "actions": [{**ACTION, "problem": ""}]},
        {**REVIEW, "actions": [{**ACTION, "execute": True}]},
    ):
        error = await submit(invalid)
        assert error["status"] == "error" and error["details"]
        assert not handoff.exists()
    review = {**REVIEW, "actions": []}
    assert (await submit(review))["status"] == "success"
    candidate = json.loads(handoff.read_text())
    assert candidate["publication_review"] == review
    assert candidate["files"] == FILES and candidate["edits"] == []
