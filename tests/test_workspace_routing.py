"""The same conversation can leave a study and resume it without merging model histories."""

import asyncio
import json
import subprocess
import sys

import pytest

import platform_runtime as runtime
from core import jobs
from core.conversation_store import checkpoint_path, conversation_path
from core.llm import LLMResponse
from core.research_intake import session_human_requests


class Model:
    def __init__(self):
        self.calls = []

    async def chat(self, messages, **kwargs):
        self.calls.append("\n".join(str(msg.content) for msg in messages))
        return LLMResponse(
            content="需要先确定研究的对象。", tool_calls=[], finish_reason="stop", usage={}
        )


def configuration(tmp_path, key):
    ws = tmp_path / key
    if not ws.exists():
        subprocess.run(["git", "init", "-q", str(ws)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(ws),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "init",
            ],
            check=True,
        )
        (ws / ".research").mkdir()
        (ws / ".research/workspace.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "project_id": "prtest",
                    "workspace_id": key,
                    "project_runtime_path": str(tmp_path / "common"),
                }
            )
        )
    return dict(
        project_id="prtest",
        session_id="session_test1",
        tenant_id="tenant",
        request_id="probe",
        home_dir=str(tmp_path / "home"),
        state_dir=str(tmp_path / "runs"),
        projects_home=str(tmp_path / "projects"),
        workspace_dir=str(ws),
        platform_context={"automaticWorkspace": True, "researchWorkspace": {"id": key}},
    )


def test_unbound_session_cannot_start_a_research_worker(tmp_path):
    raw = configuration(tmp_path, "first")
    raw["platform_context"]["researchWorkspace"] = None
    with pytest.raises(runtime.RequestError, match="resolved workspace"):
        runtime.validate_session_config(raw, require_runtime_identity=True)


@pytest.mark.asyncio
async def test_worker_returns_to_its_own_research_history_and_jobs(tmp_path):
    paths = {}
    for turn, (key, text, other) in enumerate(
        [
            ("first", "FNO_PROBE 原研究", "FOAM_PROBE"),
            ("second", "请解释 FOAM_PROBE 的作用。", "FNO_PROBE"),
            ("first", "继续原研究", "FOAM_PROBE"),
        ]
    ):
        raw = configuration(tmp_path, key)
        model = Model()
        config = runtime.validate_session_config(raw, require_runtime_identity=True)
        worker = runtime.PlatformSession(config, lambda *a, **kw: None, llm=model)
        try:
            await worker.start()
            state = worker.state
            assert state.project_worktree == tmp_path / key
            from core.project_workspace import (
                ProjectWorkspaceError, resolve_tool_path, working_directory,
            )
            from core.sandbox import model_tool_roots

            scratch = working_directory(state)
            sentinel = scratch / "scratch_marker.md"
            legacy = state.root / "scratch" / "legacy.md"
            legacy.write_text("legacy content")
            assert not resolve_tool_path(state, "legacy.md").exists()
            with pytest.raises(ProjectWorkspaceError):
                resolve_tool_path(state, str(legacy))
            writable, readonly = model_tool_roots(state)
            assert scratch in writable
            from core.sandbox import model_tool_wall
            from shared.tools.builtin import _materialize_content_sources, _missing_file_hint

            if turn == 0:
                scratch.rename(scratch.with_name("previous-study"))
                try:
                    hint = _missing_file_hint(state, scratch / "not-here.txt")
                    assert "previous-study" not in hint and "legacy.md" not in hint
                finally:
                    scratch.with_name("previous-study").rename(scratch)
            previous_probe = state.hook_state.get("_shell_probe_only")
            state.hook_state["_shell_probe_only"] = True
            wall = model_tool_wall(state)
            state.hook_state["_shell_probe_only"] = previous_probe
            assert wall.ephemeral and scratch in wall.readonly_roots
            assert not any(legacy.is_relative_to(p) for p in wall.readonly_roots)
            assert _materialize_content_sources(state, str(legacy))[2]["status"] == "error"
            if turn == 0:
                first_marker = sentinel
            else:
                previous = first_marker if turn == 1 else second_marker
                with pytest.raises(ProjectWorkspaceError):
                    resolve_tool_path(state, str(previous))
                with pytest.raises(ProjectWorkspaceError):
                    resolve_tool_path(state, str(previous), write=True)
                assert not any(previous.is_relative_to(p) for p in writable + readonly)
            if turn == 1:
                second_marker = sentinel
            if turn < 2:
                assert not sentinel.exists()
                sentinel.write_text(text)
            else:
                assert sentinel == first_marker
                assert resolve_tool_path(state, "scratch_marker.md").read_text() == "FNO_PROBE 原研究"
            assert not [
                line[:400]
                for x in worker.messages
                for line in str(x.content).splitlines()
                if other in line
            ]
            worker._app_binding = {"run_id": f"run{turn}"}
            await asyncio.wait_for(worker.turn(f"request{turn}", text), timeout=30)
            assert model.calls and all(other not in prompt for prompt in model.calls)
            assert all(other not in row["text"] for row in session_human_requests(state))
            if turn < 2:
                assert not jobs.load(state)
                jobs.declare(state, purpose=text)
                paths[key] = (conversation_path(state), checkpoint_path(state))
            else:
                assert "FNO_PROBE" in model.calls[0]
                assert (conversation_path(state), checkpoint_path(state)) == paths["first"]
                assert [j.purpose for j in jobs.load(state)] == ["FNO_PROBE 原研究"]
        finally:
            await worker.close()
    assert set(paths["first"]).isdisjoint(paths["second"])


@pytest.mark.asyncio
async def test_concurrent_sessions_cannot_silently_overwrite_a_newer_note(tmp_path):
    from core.state import State
    from shared.tools.builtin import _edit_file, _read_file, _write_file

    ws = configuration(tmp_path, "first")
    root = tmp_path / "first"
    first, second = [
        State.new("_orchestrator", tmp_path / "runs", session_id=k, project_worktree=root)
        for k in ("worker1", "worker2")
    ]
    path = "project/notes/shared.md"
    for state in (first, second):
        state.hook_state["_conversation_workspace"] = ws["platform_context"]["researchWorkspace"]["id"]
    assert (await _write_file(first, path, "base"))["status"] == "success"
    assert (await _write_file(second, path, "blind"))["status"] == "error"
    assert (await _read_file(second, path))["status"] == "success"
    assert (await _edit_file(first, path, "base", "base and update"))["status"] == "success"
    for stale in (await _write_file(second, path, "overwrite"),
                  await _edit_file(second, path, "base", "stale")):
        assert "version conflict" in stale["error"]
    assert (root / "notes/shared.md").read_text() == "base and update"
    assert (await _read_file(second, path))["status"] == "success"
    assert (await _write_file(second, path, "merged"))["status"] == "success"
    assert (root / "notes/shared.md").read_text() == "merged"


@pytest.mark.asyncio
async def test_malformed_decision_retried_once_without_replaying_response(monkeypatch):
    from core import llm, workspace_routing

    calls = []

    async def generate(self, messages, **kw):
        calls.append(str(messages))
        text = ('{"action":"use","action":"fork","title":"NOT_AN_INSTRUCTION"}'
                if len(calls) == 1 else '{"action":"create","title":"weather"}')
        return LLMResponse(content=text, tool_calls=[], finish_reason="stop", usage={"total_tokens": 12})

    monkeypatch.setattr(llm.LLMClient, "chat", generate)
    result = await workspace_routing.route_research({"brief": {"message": "start clean"}})
    assert len(calls) == 2 and all("NOT_AN_INSTRUCTION" not in text for text in calls)
    assert result == {"decision": {"action": "create", "title": "weather"}, "tokens": 24}


@pytest.mark.asyncio
@pytest.mark.parametrize("deny", [True, False])
async def test_explicit_upload_choice_is_not_silently_dropped(monkeypatch, deny):
    from core import llm, workspace_routing

    calls = []
    answer = ({"excluded_uploads": ["raw.csv"]} if deny
              else {"materials": [{"workspace_id": "w1", "name": "raw.csv"}]})

    async def generate(self, messages, **kw):
        calls.append(str(messages))
        decision = {"action": "create"}
        if len(calls) > 1:
            decision = {"action": "select", "sources": {"raw.csv": None if deny else "w1"}}
        return LLMResponse(content=json.dumps(decision), tool_calls=[], finish_reason="stop",
                           usage={"total_tokens": 10})

    monkeypatch.setattr(llm.LLMClient, "chat", generate)
    result = await workspace_routing.route_research({"brief": {
        "named_uploads": ["raw.csv"],
        "message": ("Do not reuse" if deny else "Only reuse") + " raw.csv",
    }})
    assert result == {"decision": {"action": "create", **answer}, "tokens": 20}
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_clarification_cannot_silently_lose_original_task(monkeypatch):
    from core import llm, workspace_routing

    calls = []

    async def generate(self, messages, **kw):
        calls.append(str(messages))
        return LLMResponse(content='{"action":"use","workspace_id":"w2"}', tool_calls=[],
                           finish_reason="stop", usage={})

    monkeypatch.setattr(llm.LLMClient, "chat", generate)
    with pytest.raises(ValueError, match="Missing clarification"):
        await workspace_routing.route_research({"brief": {
            "pending_request": "finish the draft",
            "message": "the 48 hour one",
        }})
    assert len(calls) == 2


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="Native restricted reads")
@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["shell", "python"])
async def test_commands_can_read_this_study_but_not_siblings_or_host(tmp_path, tool):
    import shlex

    from core.project_workspace import working_directory
    from core.state import State
    from shared.tools.builtin import _run_bash
    from shared.tools.library.python_exec import _execute_python

    configuration(tmp_path, "first")
    configuration(tmp_path, "second")
    project = tmp_path / "first"
    state = State.new("_orchestrator", tmp_path / "runs", session_id="probe",
                      project_worktree=project)
    state.hook_state["_conversation_workspace"] = "first"
    state.hook_state["_shell_probe_only"] = True
    scratch = working_directory(state)
    local = project / "record"
    local.write_text("my-study")
    (scratch / "draft").write_text("my-draft")
    hidden = [tmp_path / "second/record", tmp_path / "db.sqlite", scratch.parent / "legacy"]
    for path in hidden:
        path.write_text("outside-scope")
    script = (
        "from pathlib import Path\n"
        f"print(Path({str(local)!r}).read_text(), Path('draft').read_text())\n"
        f"for target in {list(map(str, hidden))!r}:\n"
        "    try: print(Path(target).read_text())\n"
        "    except OSError: print('blocked')\n"
    )
    if tool == "shell":
        result = await _run_bash(state, "python3 -c " + shlex.quote(script))
    else:
        result = await _execute_python(state, code=script)
    assert result["status"] == "success", result
    output = result.get("stdout_tail", result.get("stdout", ""))
    assert "my-study my-draft" in output and output.count("blocked") == len(hidden), result
    assert "outside-scope" not in output


@pytest.mark.asyncio
async def test_explicit_reference_correction_cannot_switch_to_a_different_study(monkeypatch):
    from core import llm, workspace_routing

    answers = iter(['{"action":"create"}', '{"action":"use","workspace_id":"w1"}'])

    async def generate(self, messages, **kw):
        return LLMResponse(content=next(answers), tool_calls=[], finish_reason="stop", usage={})

    monkeypatch.setattr(llm.LLMClient, "chat", generate)
    with pytest.raises(ValueError, match="Unexpected destination"):
        await workspace_routing.route_research({"brief": {
            "message": "Start a new study with evidence from notes/source.md",
            "named_references": ["notes/source.md"],
        }})


def test_file_correction_retains_objective_and_cannot_drop_another_filename():
    from core.workspace_routing import _apply_sources

    brief = {"named_uploads": ["rain.csv"], "named_references": ["notes/setup.md"]}
    original = {"action": "create", "title": "Winter", "objective": "peak", "materials": []}
    correction = {"action": "select", "sources": {"notes/setup.md": "w1", "rain.csv": "w2"}}
    assert _apply_sources(brief, original, correction) == {
        **original,
        "materials": [{"workspace_id": "w2", "name": "rain.csv"}],
        "references": [{"workspace_id": "w1", "name": "notes/setup.md"}],
    }
    del correction["sources"]["rain.csv"]
    with pytest.raises(ValueError, match="Unresolved input"):
        _apply_sources(brief, original, correction)
