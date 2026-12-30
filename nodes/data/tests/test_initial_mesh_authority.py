"""Exercise the first-turn hook before any real file, CAD or network operation."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import side_effect_contract, tool_registry
from core.llm import LLMMessage
from core.state import State
from nodes.data import data_agent_loop, workspace
from nodes.data.tools import scientific_mesh as mesh

ZH = "请使用 /tmp/test.step 生成 MSH4 四面体网格，单位 mm，目标尺寸 2 mm，最小尺寸 1 mm。"
EN = "/tmp/test.step units mm, target size 2 mm, minimum size 1 mm, tetrahedral MSH4 grid. "


@pytest.mark.parametrize(
    "request_text,dispatch,read_only,allowed",
    [
        (ZH, ZH, False, True),
        (EN + "Generate a mesh.", EN + "Generate a mesh.", False, True),
        (ZH, ZH, True, False),
        ("等我许可再执行。" + ZH, ZH, False, False),
        ("只做分析。" + ZH, ZH, False, False),
        (ZH, "等我许可再执行。" + ZH, False, False),
        (ZH + "先列出计划，等待回复。", ZH, False, False),
        (EN + "Don't generate a mesh.", EN + "Generate a mesh.", False, False),
        (EN + "Without any execution, explain how to generate a mesh.", ZH, False, False),
        (EN + "Generate a mesh.", EN + "Generate a mesh if approved.", False, False),
        (EN + "Can you generate a mesh?", ZH, False, False),
        (ZH, ZH.replace("test.step", "test.step.backup"), False, False),
        (ZH, ZH.replace("2 mm", "5 mm"), False, False),
    ],
    ids=[
        "direct-zh",
        "direct-en",
        "read-only",
        "await-permission",
        "analysis-only",
        "dispatch-deferred",
        "await-reply",
        "negative",
        "explain",
        "conditional",
        "question",
        "different-path",
        "different-size",
    ],
)
@pytest.mark.asyncio
async def test_first_turn_needs_an_unconditional_user_and_dispatch(
    tmp_path, monkeypatch, request_text, dispatch, read_only, allowed
):
    state = State.new("data", tmp_path / "runs", project_id="p", session_id="s")
    state.parent_dispatch_id = "dispatch"
    state.parent_run_id = "parent"
    state.hook_state["node_inputs"] = {"task": dispatch}
    if read_only:
        side_effect_contract.declare_read_only(state)
    messages = [LLMMessage(role="user", content=request_text)]
    ctx = SimpleNamespace(state=state, turn=1, messages=messages, harness=SimpleNamespace(tools=[]))
    monkeypatch.setattr(data_agent_loop, "load_intake", lambda _: {"original_text": request_text})
    monkeypatch.setattr(data_agent_loop, "_parent_request_messages", lambda *_: messages)
    monkeypatch.setattr(
        tool_registry,
        "list_tools_for_node",
        lambda *a, **kw: [
            SimpleNamespace(name="prepare_scientific_mesh"),
            SimpleNamespace(name="execute_preprocessing_python"),
        ],
    )
    monkeypatch.setattr(workspace, "work_root", lambda _: tmp_path)
    monkeypatch.setattr(workspace, "require_writable_output", lambda _, p: p)
    execute = AsyncMock(return_value={"status": "error", "error": "simulated offline input"})
    monkeypatch.setattr(tool_registry, "execute", execute)
    await mesh._initial_mesh(ctx)
    assert (tmp_path / "initial_mesh").exists() is allowed
    if allowed:
        assert execute.await_count == 1
        assert execute.await_args.args[0] == "execute_preprocessing_python"
        assert execute.await_args.kwargs["input_files"] == {"cad": "/tmp/test.step"}
    else:
        execute.assert_not_awaited()
