"""conversation_store：chat.py 与 run_e2e_dogfood.py 共用的对话持久化（2026-07-08）。

根因回归：两个入口各自维护 conversation.json 读写，dogfood 写 list、chat 写
dict 且读取假定 dict —— 换入口续连直接 `'list' object has no attribute 'get'`
崩溃；且 list 格式丢 scratchpad/hook_state，导致 first-turn 引导重复注入。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from core.conversation_store import (
    conversation_path,
    load_conversation,
    save_conversation,
)
from core.llm import LLMMessage
from core.state import State


def _make_state(tmp_path: Path) -> State:
    root = tmp_path / "orchestrator__test-proj"
    root.mkdir(parents=True)
    return State(run_id="orchestrator__test-proj", node_type="_orchestrator",
                 root=root, project_id="test-proj", project_root=None)


def test_round_trip_preserves_messages_and_metadata(tmp_path):
    state = _make_state(tmp_path)
    state.tokens_used = 12345
    state.tool_calls_made = 7
    state.scratchpad = "note 1\nnote 2"
    state.hook_state["auto_approve_enabled"] = True
    msgs = [
        LLMMessage(role="system", content="sys"),
        LLMMessage(role="user", content="你好"),
        LLMMessage(role="assistant", content="回复",
                    reasoning_content="思考过程"),
        LLMMessage(role="assistant", content=None,
                    tool_calls=[{"id": "c1", "type": "function",
                                  "function": {"name": "f", "arguments": "{}"}}]),
        LLMMessage(role="tool", content="result", tool_call_id="c1", name="f"),
    ]
    save_conversation(state, msgs)

    state2 = _make_state(tmp_path / "reload")
    state2.root = state.root   # 指向同一存储目录
    loaded = load_conversation(state2)
    assert loaded is not None and len(loaded) == 5
    assert loaded[1].content == "你好"
    assert loaded[2].reasoning_content == "思考过程"
    assert loaded[3].tool_calls[0]["id"] == "c1"
    assert loaded[4].tool_call_id == "c1" and loaded[4].name == "f"
    # 元数据恢复（之前 dogfood 的 list 格式把这些全丢了）
    assert state2.tokens_used == 12345
    assert state2.tool_calls_made == 7
    assert state2.scratchpad == "note 1\nnote 2"
    assert state2.hook_state.get("auto_approve_enabled") is True


def test_legacy_list_format_still_loads(tmp_path):
    """旧 dogfood 写的裸 list 格式必须能读（换入口续连不再崩）。"""
    state = _make_state(tmp_path)
    legacy = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi", "tool_call_id": None,
         "name": None, "tool_calls": None},
        {"role": "assistant", "content": "yo"},
    ]
    conversation_path(state).write_text(
        json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    loaded = load_conversation(state)
    assert loaded is not None and len(loaded) == 3
    assert loaded[2].content == "yo"
    # 元数据在旧格式里不存在 → 保持默认值，不崩
    assert state.tokens_used == 0


def test_missing_and_corrupt_files(tmp_path):
    state = _make_state(tmp_path)
    assert load_conversation(state) is None          # 不存在
    conversation_path(state).write_text("{not json", encoding="utf-8")
    assert load_conversation(state) is None          # 损坏
    conversation_path(state).write_text('"just a string"', encoding="utf-8")
    assert load_conversation(state) is None          # 非 dict 非 list


def test_hook_state_unjsonable_values_dropped(tmp_path):
    state = _make_state(tmp_path)
    state.hook_state["good"] = {"a": 1}
    state.hook_state["bad"] = {1, 2, 3}      # set 不可 json
    save_conversation(state, [LLMMessage(role="user", content="x")])
    data = json.loads(conversation_path(state).read_text(encoding="utf-8"))
    assert "good" in data["hook_state"]
    assert "bad" not in data["hook_state"]


def test_chat_and_dogfood_share_the_store():
    """两个入口必须 import 同一实现，不得自带副本（回归护栏）。"""
    import importlib.util
    root = Path(__file__).resolve().parent.parent
    for fname in ("chat.py", "scripts/run_e2e_dogfood.py"):
        src = (root / fname).read_text(encoding="utf-8")
        assert "core.conversation_store" in src, f"{fname} 未使用共享 conversation_store"
        # 不允许再出现本地私有的 conversation.json 写入逻辑
        assert src.count('json.dumps(payload') == 0, f"{fname} 仍有自带的持久化副本"


def test_explicit_cancel_retires_only_its_local_execution(tmp_path):
    from core.child_dispatch import checkpoint
    from core.conversation_store import (checkpoint_path, msg_to_jsonable, retire_cancelled_dispatches,
                                         unresolved_tool_calls, write_snapshot)

    for legacy in (True, False):
        state = _make_state(tmp_path / str(legacy))
        state.platform_run_id = "replacement"
        calls = [{"id": key, "function": {"name": "run_node", "arguments": "{}"}}
                 for key in ("completed", "inflight")]
        messages = [LLMMessage(role="assistant", tool_calls=calls)]
        state.append_transcript("platform_request_start", request_id="turn-old")
        data = {"messages": [msg_to_jsonable(m) for m in messages], "tool_dispatch": "inflight",
                "written_at": "2029-01-01T01:00:00Z",
                "child_dispatches": {"a": {"call_id": "inflight", "child_run_id": "real",
                                           "node_type": "experiment"},
                                     "b": {"call_id": "different", "background": True,
                                           "node_type": "analysis", "platform_run_id": "another"}}}
        if not legacy:
            data["platform_run_id"] = "old"
            data["child_dispatches"]["a"]["platform_run_id"] = "old"
        state.append_transcript("tool_result", tool_call_id="completed", name="run_node",
                                content='{"status":"success","value":42}')
        write_snapshot(checkpoint_path(state), data)
        retire_cancelled_dispatches(state, messages, {"unrelated"})
        assert checkpoint(state)["tool_dispatch"] == "inflight"
        retire_cancelled_dispatches(state, messages, {"old"})
        facts = {m.tool_call_id: json.loads(m.content) for m in messages if m.role == "tool"}
        assert facts["completed"]["value"] == 42
        assert facts["inflight"]["status"] == "cancelled"
        assert facts["inflight"]["physical_outcome"] == "unconfirmed"
        assert not unresolved_tool_calls(messages)
        assert set(checkpoint(state)["child_dispatches"]) == {"b"}
        assert checkpoint(state)["tool_dispatch"] is None
        before = checkpoint_path(state).read_bytes()
        retire_cancelled_dispatches(state, messages, {"old"})
        assert checkpoint_path(state).read_bytes() == before


def test_cancel_retires_only_the_owning_job_observer_even_without_a_tool_call(tmp_path):
    from core import job_wait
    from core.conversation_store import checkpoint_path, retire_cancelled_dispatches, write_snapshot

    identity = {"resource_id": "cluster", "job_id": "123"}
    for scenario in ("legacy", "no-checkpoint", "different-checkpoint"):
        state = _make_state(tmp_path / scenario)
        state.platform_run_id = None if scenario == "legacy" else "stopped"
        job_wait.register(state, "remote_job", {"action": "wait", **identity}, identity)
        if scenario != "no-checkpoint":
            owner = "stopped" if scenario == "legacy" else "other"
            write_snapshot(checkpoint_path(state), {"platform_run_id": owner, "messages": []})
        state.platform_run_id = "new"
        retire_cancelled_dispatches(state, [], {"other"})
        assert job_wait.load(state)["identity"] == identity
        retire_cancelled_dispatches(state, [], {"stopped"})
        assert job_wait.load(state) is None


def test_checkpoints_reuse_unchanged_history_and_recheck_edits(tmp_path, monkeypatch):
    from core import secrets
    from core.agent_loop import _persist_messages_checkpoint
    from core.conversation_store import checkpoint_path, msg_to_jsonable

    state = _make_state(tmp_path)
    marker = "credential-registered-later"
    args = {"name": "fetch", "arguments": '{"password":"never-store"}'}
    messages = [
        LLMMessage("user", [{"type": "text", "text": "原文"}]),
        LLMMessage("assistant", tool_calls=[{"id": "a", "function": args}]),
        LLMMessage("tool", marker, tool_call_id="a"),
        *[LLMMessage("user", f"history-{n}") for n in range(256)],
    ]
    visited = []
    walk = secrets._walk

    def observe(value, credentials):
        if isinstance(value, str) and value.startswith("history-"):
            visited.append(value)
        return walk(value, credentials)

    monkeypatch.setattr(secrets, "_walk", observe)

    def save(turn):
        visited.clear()
        _persist_messages_checkpoint(state, messages, turn=turn)
        seen = visited.copy()
        saved = json.loads(checkpoint_path(state).read_bytes())
        assert saved["messages"] == secrets.redact([msg_to_jsonable(m) for m in messages])
        assert saved["turn"] == turn and saved["scratchpad"] == state.scratchpad
        assert "never-store" not in str(saved)
        return seen

    assert len(save(1)) == 256
    state.scratchpad = "new state"
    messages.append(LLMMessage("user", "follow up"))
    assert "history-0" not in save(2)
    messages[0].content[0]["text"] = "修改"
    args["arguments"] = '{"query":"different"}'
    messages[-3].content = "edited"
    save(3)
    monkeypatch.setenv("TEST_CHECKPOINT_API_KEY", marker)
    save(4)
    assert marker not in checkpoint_path(state).read_text()
    del messages[2:]
    save(5)
    messages.clear()
    save(6)


def test_checkpoint_write_failure_preserves_last_commit_and_retry(tmp_path, monkeypatch):
    from core.agent_loop import _persist_messages_checkpoint, load_messages_checkpoint
    from core.conversation_store import checkpoint_path

    state = _make_state(tmp_path)
    messages = [LLMMessage("user", "prior")]
    _persist_messages_checkpoint(state, messages, turn=1)
    saved = checkpoint_path(state).read_bytes()
    messages.append(LLMMessage("user", "next"))

    def fail_sync(fd):
        raise OSError("disk full")

    with monkeypatch.context() as failure:
        failure.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError, match="disk full"):
            _persist_messages_checkpoint(state, messages, turn=2)
    assert checkpoint_path(state).read_bytes() == saved
    _persist_messages_checkpoint(state, messages, turn=2)
    assert load_messages_checkpoint(state) == (messages, 2)


def test_large_uncached_blocks_still_round_trip(tmp_path, monkeypatch):
    from core.conversation_store import CheckpointHistory, write_snapshot

    history = CheckpointHistory()
    monkeypatch.setattr(history, "_CACHE_BYTES", 1024)
    payload = {"messages": [{"content": "🧪" * 2048}] + [{"content": "text"}] * 128}
    path = tmp_path / "history.json"
    for _ in range(2):
        write_snapshot(path, payload, history=history)
        assert json.loads(path.read_bytes()) == payload
        assert all("🧪" not in block for block in history._blocks.values())
