import json

import pytest

from core.agent_loop import run_loop
from core.bootstrap import bootstrap
from core.coordinator_turn import completed
from core.llm import LLMMessage, LLMResponse
from core.loader import load_harness
from core.state import State


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_first_remote_operation_or_single_discovery(tmp_path, monkeypatch, bound):
    from core import remote_resources
    bootstrap()
    calls = []

    async def resources(state):
        return ("demo-machine",) if bound else ()

    async def operation(state, action, **args):
        calls.append((action, args.get("resource_id")))
        return {"status": "success", "state": "succeeded"}

    monkeypatch.setattr(remote_resources, "bound_resources", resources)
    monkeypatch.setattr("shared.tools.library.remote_resources.call", operation)
    state = State.new("_orchestrator", tmp_path, project_id="project", session_id="session")
    rounds = []

    class Model:
        async def chat(self, messages, **kwargs):
            schemas = {t["function"]["name"]: t["function"] for t in kwargs["tools"]}
            rounds.append(set(schemas))
            dispatch = schemas["run_node"]["parameters"]
            selection = dispatch["properties"]["node_inputs"]
            assert "task" not in dispatch["required"]
            fields = selection["properties"]
            assert fields["complete_manuscript"]["type"] == "boolean"
            assert fields["writing_work"]["properties"]["final_review_scope"]["enum"] == ["full"]
            assert "before_revision" in fields["review_sequence"]["enum"]
            assert fields["material_paths"]["items"]["type"] == "string"
            assert fields["revision_items"]["items"]["required"] == ["location", "check"]
            assert {"edit_target", "artifact_id", "review_target"} <= fields.keys()
            assert selection.get("additionalProperties", True) is not False
            if len(rounds) == 1 and bound:
                assert "demo-machine" in schemas["remote_exec"]["description"]
                name, args = "remote_exec", {"resource_id": "demo-machine", "command": "pwd"}
            elif len(rounds) == 1:
                assert len(schemas) == 10
                assert {"remote_job", "remote_file", "remote_exec", "execute_python"}.isdisjoint(schemas)
                name, args = "discover_tools", {"group": "project"}
            elif len(rounds) == 2 and not bound:
                assert "query_project_status" in schemas
                assert "query_project_status" in json.loads(messages[-1].content)["available"]
                name, args = "query_project_status", {}
            else:
                return LLMResponse(content="Done.", tool_calls=[], finish_reason="stop", usage={})
            return LLMResponse(content="", finish_reason="tool_calls", usage={}, tool_calls=[{
                "id": f"call-{len(rounds)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}])

    result = await run_loop(load_harness("_orchestrator"), state, [LLMMessage(role="user", content="inspect")], Model())
    assert result.status == "completed" and completed(state)
    assert len(rounds) == (2 if bound else 3)
    assert calls == ([("exec", "demo-machine")] if bound else [])
    state.hook_state["human_intake_ref"] = {"index": 2}
    assert not completed(state)


def test_registered_main_source_keeps_its_author(tmp_path):
    import subprocess
    from core.ledger import write_record
    from core.project_workspace import ProjectWorkspaceError, resolve_tool_path
    from core.sandbox import model_tool_roots

    project = tmp_path / "work"
    project.mkdir()
    subprocess.run(["git", "init", "-q", project], check=True)
    subprocess.run(["git", "-C", project, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "--allow-empty", "-qm", "Initial workspace"], check=True)
    original = State.new("writing", tmp_path / "runs", project_id="p", session_id="s", project_worktree=project)
    brief = State.new("writing", tmp_path / "runs", project_id="p", session_id="s", project_worktree=project)
    entry = project / "paper" / "main.tex"
    entry.write_text("Original version")
    write_record(project, artifact_type="manuscript", name="paper", content="Paper",
                 metadata={"source_path": str(entry)}, directory="paper/artifacts",
                 produced_by_node_type="writing", produced_by_run_id=original.run_id, frozen=True)
    with pytest.raises(ProjectWorkspaceError):
        resolve_tool_path(brief, str(entry), write=True)
    assert entry in model_tool_roots(brief)[1]
    assert resolve_tool_path(original, str(entry), write=True) == entry
    assert resolve_tool_path(brief, str(entry.with_name("brief.md")), write=True) == entry.with_name("brief.md")
