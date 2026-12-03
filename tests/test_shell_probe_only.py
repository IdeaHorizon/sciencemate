"""Read-only execution uses the real OS wall, without a command-method classifier.

The wiring tests here preserve the harness flag and assert that a successful
invocation is not labelled a violation from its command text. Physical read and
write behavior is covered by test_the_orchestrator_shell_is_read_only.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from core.bootstrap import bootstrap
from core.loader import load_harness
from core.state import State

bootstrap()

# ══ 2. run_bash 集成（flag 生效 / 不设不影响）═══════════════════════════════════

def _events(state: State) -> list[dict]:
    import json
    if not state.transcript_path.exists():
        return []
    return [json.loads(l) for l in state.transcript_path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture()
def _no_real_shell(monkeypatch):
    """Isolate result/transcript shape; real OS behavior is tested separately."""
    async def _fake_spawn(cmd, **kw):
        return "ok", 0, b"ran\n", b""

    monkeypatch.setattr("shared.tools.builtin.spawn_and_wait", _fake_spawn)


@pytest.mark.asyncio
async def test_command_spelling_does_not_create_a_violation_record(tmp_path: Path, _no_real_shell):
    """A command token never produces an inferred-violation event or field."""
    from core.tool_registry import execute as execute_tool

    state = State.new(node_type="_orchestrator", base_dir=tmp_path, project_id="p_po")
    state.hook_state["_shell_probe_only"] = True
    res = await execute_tool("run_bash", state, cmd="echo 'raw_results = ...' | tee probe.txt")
    assert "探查专用" not in (res.get("error") or ""), res
    assert "probe_only_shell_violation" not in res, res
    witnessed = [e for e in _events(state) if e.get("event") == "probe_only_shell_violation"]
    assert witnessed == []


@pytest.mark.asyncio
async def test_heredoc_is_not_labelled_as_a_method_violation(tmp_path: Path, _no_real_shell):
    """Inline Python is an execution method, not a permission category."""
    from core.tool_registry import execute as execute_tool

    state = State.new(node_type="_orchestrator", base_dir=tmp_path, project_id="p_po2")
    state.hook_state["_shell_probe_only"] = True
    res = await execute_tool("run_bash", state,
                              cmd="python3 - <<'EOF'\nprint(1+1)\nEOF")
    assert "探查专用" not in (res.get("error") or ""), res
    assert "probe_only_shell_violation" not in res, res
    assert not any(e.get("event") == "probe_only_shell_violation" for e in _events(state))


@pytest.mark.asyncio
async def test_run_bash_allows_probe_in_probe_mode(tmp_path: Path):
    from core.tool_registry import execute as execute_tool

    state = State.new(node_type="_orchestrator", base_dir=tmp_path, project_id="p_po3")
    state.hook_state["_shell_probe_only"] = True
    res = await execute_tool("run_bash", state, cmd="echo probe-ok && ls /tmp > /dev/null 2>&1; echo done")
    assert res["status"] == "success", res
    assert "probe-ok" in res.get("stdout_tail", "")


@pytest.mark.asyncio
async def test_ordinary_node_can_write_its_owned_workspace(tmp_path: Path):
    """An ordinary node keeps its owned workspace without access to control roots."""
    from core.tool_registry import execute as execute_tool

    state = State.new(node_type="postprocess", base_dir=tmp_path, project_id="p_po4")
    from core.project_workspace import working_directory
    target = working_directory(state) / "ok.txt"
    res = await execute_tool("run_bash", state, cmd=f"echo data > {target}")
    assert res["status"] == "success", res
    assert target.exists()


# ══ 3. harness 装配链（yaml → NodeHarness → agent_loop → hook_state）══════════

def test_orchestrator_harness_declares_probe_only():
    h = load_harness("_orchestrator")
    assert h.shell_probe_only is True


def test_other_nodes_default_off():
    for node in ("experiment", "literature", "writing"):
        assert load_harness(node).shell_probe_only is False, node


@pytest.mark.asyncio
async def test_agent_loop_propagates_flag(tmp_path: Path):
    """run_loop 开始即把 harness.shell_probe_only 写进 hook_state（显式赋值，
    orchestrator 持久 hook_state 也能随 yaml 改动更新）。"""
    from core.agent_loop import run_loop
    from core.harness import NodeHarness
    from core.llm import LLMMessage

    class _StubLLM:
        async def chat(self, *a, **kw):
            from core.llm import LLMResponse
            return LLMResponse(content="done", tool_calls=[],
                                finish_reason="stop", usage={})

    h = NodeHarness(node_type="_orchestrator")
    h.shell_probe_only = True
    state = State.new(node_type="_orchestrator", base_dir=tmp_path, project_id="p_po5")
    await run_loop(h, state, [LLMMessage(role="user", content="hi")], _StubLLM())
    assert state.hook_state["_shell_probe_only"] is True
