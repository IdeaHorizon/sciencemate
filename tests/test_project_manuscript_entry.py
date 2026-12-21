"""The App's project entry delegates manuscript ownership, including after an upgrade."""
import json
import subprocess

import pytest

import chat
from core.bootstrap import bootstrap
from core.conversation_store import save_conversation
from core.llm import LLMMessage, opening_system_prompt
from core.loader import list_harnesses, load_harness
from core.tool_registry import list_tools_for_node
from platform_runtime import PlatformSession


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_author", [False, True])
async def test_project_manuscript_entry_keeps_history_and_exposes_writing(tmp_path, monkeypatch, legacy_author):
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "home"))
    bootstrap()
    workspace = tmp_path / "project"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    subprocess.run(["git", "-C", str(workspace), "-c", "user.name=Tester", "-c",
                    "user.email=test@example.test", "commit", "-q", "--allow-empty", "-m", "Project"], check=True)
    config = dict(request_id="turn", tenant_id="tenant", project_id="project",
                  session_id="session", home_dir=tmp_path / "home", workspace_dir=workspace)
    app = PlatformSession(config, lambda *args, **kwargs: None)
    app.base_dir = tmp_path / "runs"
    if legacy_author:
        prior = app._state_step()
        (prior.root / "session_entry.json").write_text(json.dumps({"node_type": "research"}))
        save_conversation(prior, [opening_system_prompt("Historical direct-author role"),
                                  LLMMessage(role="user", content="Keep this study history.")])

    app.state = app._state_step()
    assert app.state.node_type == "_orchestrator"
    app.harness = load_harness(app.state.node_type)
    messages = app._conversation_step(chat)

    async def inspect_turn(harness, state, current, llm):
        assert current[0].role == "system"
        assert "Historical direct-author role" not in current[0].content
        assert "writing" in current[0].content
        assert all(current[0].content.count(item) == 1 for item in [*harness.rules, *harness.guidelines])
        assert any(m.content == "Keep this study history." for m in current) == legacy_author
        tools = {t.name for t in list_tools_for_node(state.node_type, harness.tools, state=state)}
        assert "run_node" in tools and "submit_manuscript" not in tools

    monkeypatch.setattr(chat, "run_loop", inspect_turn)
    await chat._run_one_turn_raw(app.state, app.harness, messages, None, "Prepare this study for submission.")
    author = load_harness("writing")
    assert "research" not in list_harnesses()
    author_tools = list_tools_for_node("writing", author.tools)
    assert "submit_manuscript" in {t.name for t in author_tools}
    assert all("research" not in (tool.allowed_node_types or []) for tool in author_tools)
