"""The CLI adapts the shared runtime without becoming a worker dependency."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import chat as runtime
from cli import chat, commands, terminal

ROOT = Path(__file__).resolve().parents[2]


def test_worker_import_does_not_load_the_terminal():
    script = (
        "import sys, chat, platform_runtime; "
        "print(__import__('json').dumps(sorted(n for n in sys.modules "
        "if n == 'cli' or n.startswith('cli.') or n == 'readline')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert json.loads(result.stdout) == []


def test_frontend_restores_output_on_failure(monkeypatch):
    previous = object()
    monkeypatch.setattr(runtime, "_terminal_output", previous)

    async def fail():
        assert runtime._terminal_output is terminal
        raise RuntimeError("frontend stopped")

    monkeypatch.setattr(chat, "_run_repl", fail)
    with pytest.raises(RuntimeError, match="frontend stopped"):
        asyncio.run(chat._main())
    assert runtime._terminal_output is previous


def test_slash_command_calls_the_shared_control(monkeypatch):
    called = []
    shown = []
    state = SimpleNamespace(hook_state={})
    monkeypatch.setattr(runtime, "_continuous_loop", lambda _: True)
    monkeypatch.setattr(runtime, "_set_continuous_loop", lambda s, on: called.append((s, on)))
    monkeypatch.setattr(terminal, "_emit_above_prompt", shown.append)

    assert asyncio.run(commands._handle_slash("/stop", state, [])) is False
    assert called == [(state, False)]
    assert shown


@pytest.mark.parametrize(("flags", "mode"), [
    ([], "assisted"), (["--continuous"], "unattended"),
    (["--continuous", "--autonomy", "autonomous"], "autonomous"),
])
def test_task_file_runs_in_the_named_session(tmp_path, flags, mode):
    task = tmp_path / "request.txt"
    task.write_text("What is two plus two?", encoding="utf-8")
    script = """
from core.llm import LLMClient, LLMResponse
from cli.chat import main

async def answer(self, messages, **kwargs):
    import os
    from core import pause_driver
    from shared.lib import dangerous_commands as dc
    expected = os.environ["EXPECTED_MODE"]
    assert pause_driver.unattended() == (expected == "unattended")
    assert pause_driver.uses_independent_review() == (expected != "assisted")
    assert not dc.bypass_enabled() and not dc.PREAUTHORIZED_CATEGORIES
    return LLMResponse(content="Four.", tool_calls=[], finish_reason="stop", usage={})

LLMClient.chat = answer
raise SystemExit(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", script, "--project", "example", "--session", "first",
         "--task-file", str(task), "--json", *flags],
        cwd=ROOT,
        env={**os.environ, "EXPECTED_MODE": mode, "HARNESS_FRAMEWORK_HOME": str(tmp_path / "home"),
             "HARNESS_FRAMEWORK_PROJECTS_HOME": str(tmp_path / "projects"),
             "HARNESS_FRAMEWORK_ORG_HOME": str(tmp_path / "org"),
             "LLM_BASE_URL": "http://127.0.0.1:9/v1", "LLM_MODEL": "local-test"},
        capture_output=True, text=True, timeout=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    [receipt] = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    assert receipt["status"] == "complete" and receipt["reply"] == "Four."
    assert receipt["run_id"] == "orchestrator__example__session__first"


@pytest.mark.parametrize("entry", [["-m", "cli"], ["chat.py"]])
def test_both_launchers_support_help_without_a_session(tmp_path, entry):
    home = tmp_path / "harness-home"
    result = subprocess.run(
        [sys.executable, *entry, "--help"],
        cwd=ROOT,
        env={**os.environ, "HARNESS_FRAMEWORK_HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--project" in result.stdout
    assert "--session" in result.stdout
    assert not home.exists()


@pytest.mark.parametrize("entry", [["-m", "cli"], ["chat.py"]])
def test_both_launchers_can_exit_an_actual_repl(tmp_path, entry):
    env = {
        **os.environ,
        "HARNESS_FRAMEWORK_HOME": str(tmp_path / "home"),
        "LLM_API_KEY": "unused-cli-smoke",
        "LLM_BASE_URL": "http://127.0.0.1:9/v1",
        "LLM_MODEL": "cli-smoke",
        "HARNESS_DISABLE_SEMANTIC_DEDUP": "1",
    }
    result = subprocess.run(
        [sys.executable, *entry],
        input="/exit\n",
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "对话已保存到" in result.stdout
    assert "会话正常结束" in result.stdout


def test_stream_only_suppresses_a_full_echo_of_the_latest_response(monkeypatch):
    chunks, replies = [], []
    monkeypatch.setattr(
        terminal, "_stream_write", lambda text, header: chunks.append((text, header)),
    )
    monkeypatch.setattr(terminal, "_stream_end", lambda: None)
    monkeypatch.setattr(terminal, "_emit_above_prompt", lambda text: None)
    monkeypatch.setattr(terminal, "_print_reply", replies.append)

    stream = chat._CoordinatorStream()
    for chunk in ["还不能说", "实验已停止。", None, "已", "停止。", None]:
        stream(chunk)
    assert [bool(header) for _, header in chunks] == [True, False, False, False]
    stream.finish("已停止。")
    assert not replies
    stream.finish("实验已停止。")
    assert replies == ["实验已停止。"]
    stream(None)  # a later tool-only response has no public echo
    stream.finish("已停止。")
    assert replies == ["实验已停止。", "已停止。"]


def test_child_progress_keeps_tool_arguments_out_of_the_terminal(monkeypatch):
    lines = []
    monkeypatch.setattr(terminal, "_emit_above_prompt", lines.append)
    monkeypatch.setattr(terminal, "note_activity", lambda _: None)
    child = SimpleNamespace(node_type="analysis", depth=1)
    chat._show_progress(child, "search_kb", {"query": "INTERNAL hypothesis"})
    assert "analysis" in lines[-1] and "search_kb" in lines[-1] and "INTERNAL" not in lines[-1]
    root = SimpleNamespace(node_type="_orchestrator", depth=0)
    chat._show_progress(root, "run_node", {"node_type": "writing", "task": "INTERNAL handoff"})
    assert "writing" in lines[-1] and "INTERNAL" not in lines[-1]


def test_a_child_return_is_not_always_success_and_questions_remain_complete(monkeypatch):
    shown = []
    monkeypatch.setattr(terminal, "_print_speaker", lambda who, text: shown.append((who, text)))
    monkeypatch.setattr(terminal, "note_activity", lambda _: None)
    chat._show_child_status({
        "kind": "completed", "status": "blocked", "node_type": "analysis",
        "node_task_outcome": {"findings": "INTERNAL"},
    })
    assert shown == [("后台 analysis", "受阻")]
    question = "具体操作范围" * 50 + " 拒绝或允许？"
    chat._show_child_status({
        "kind": "paused", "node_type": "data", "run_id": "r1", "question": question,
    })
    assert shown[-1][0] == "后台 data"
    assert "[r1]" in shown[-1][1] and question in shown[-1][1] and "/answer" in shown[-1][1]
