"""停靠中的无人值守被一句话叫醒 —— `min(定时器, 有人说话)`。

## 现场（wangd 2026-08-21）

一条 unattended run 报了 blocked（writing 被一道门禁挡住），于是**停靠**并按
小时退避复查：30min → 2h → **4h**。早上用户问「怎么样了？」——

- 那句话确实被取走了（drain 循环 1 秒一轮，一直在跑）；
- 但循环本身停在 `await asyncio.sleep(14400)` 上，**不可中断**。

停靠的语义从来就是「最长别叫我」，不是「必须睡够」（`chat.py` 里那句注释的
原文）。语义早就写对了，只有那一行 sleep 没照做。

顺带被拖住的还有**停止**：停止的时延上界本该由我方节拍定（1s 邮箱 + 0.5s
生成侧，PR#556），而这行 sleep 把它变成"最长等到下一个复查点"。CLI 那边的
退避是 1 秒一跳、每跳查一次 `_continuous_running`；平台这边没有 —— 同一份
策略，两个前端的 I/O 层各判各的。

测试通过命令面投递插话和停止。等收到停靠记录再投，观察唤醒和复查的先后顺序。
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from core.llm import LLMResponse
from platform_runtime import RequestSource, serve_jsonl

from tests.test_platform_runtime import _FakeLLM

_PARK_S = 3600.0
_PROBE = "复查：还堵着吗？"


class _QueuedSource(RequestSource):
    """一个可以**在跑轮中继续投喂**的命令面。

    从前这里是 `io.StringIO` —— 一次性把所有请求摆好，读完就 EOF。那种源
    表达不了本测试现在要验的事：一轮正在飞的时候，**又来了一条命令**。
    P1-1 之前它也确实表达不了，因为请求循环那时是串行的。
    """

    def __init__(self, initial: list[dict]) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        for request in initial:
            self._queue.put_nowait(json.dumps(request, ensure_ascii=False) + "\n")

    def send(self, request: dict) -> None:
        self._queue.put_nowait(json.dumps(request, ensure_ascii=False) + "\n")

    def eof(self) -> None:
        self._queue.put_nowait(None)

    async def readline(self, limit: int) -> str:
        line = await self._queue.get()
        return line if line is not None else ""


def _done(text: str) -> LLMResponse:
    return LLMResponse(
        content=text, tool_calls=[], finish_reason="stop",
        usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    )


async def _drive(tmp_path: Path, monkeypatch, command: str | None) -> tuple[list[str], bool]:
    """Run the real request loop. Inject input only after the worker announces parking."""
    from core import session_driver

    # 真的 Git 工作区：`workspace_dir` 要过 `git rev-parse --show-toplevel`，
    # 而收件箱就落在它下面。假目录会让 init 直接报 ProjectWorkspaceError ——
    # 那样测的是"init 失败"，不是停靠。
    worktree = tmp_path / "wt"
    worktree.mkdir(parents=True, exist_ok=True)
    for git_args in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "park@test"],
        ["git", "config", "user.name", "park"],
        ["git", "commit", "-q", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(git_args, cwd=worktree, check=True)

    # 策略层要求一段长退避 —— 这正是 blocked 停靠的形状。这里不去真的触发
    # blocked 判定（那是策略层的事，另有测试），只固定它的**输出**：
    # 「等 _PARK_S 再问我一次」。被测的是等待这段路怎么走。
    from core.session_driver import SessionAction

    calls = {"n": 0}

    async def parked_next_action(state, reply, *, reason: str = "", **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return SessionAction(
                kind="prompt", prompt=_PROBE,
                delay_s=_PARK_S, reason="blocked_parked",
            )
        # 醒来之后直接收尾：真策略层的判断另有测试，这里只验"醒没醒"。
        return SessionAction(kind="stop", reason="test_done")

    llm = _FakeLLM([_done(f"第 {n + 1} 轮") for n in range(6)])
    requests = [
        {
            "op": "init", "request_id": "init-p",
            "tenant_id": "tenant-test", "project_id": "project-p",
            "session_id": "session-p",
            "home_dir": str(tmp_path / "isolated-home"),
            # ⚠️ 字段名是 `workspace_dir`。写成 `project_worktree` 会被静默忽略
            # → `state.project_worktree` 是 None → drain 循环开头就 return，
            # 收件箱永远没人取。第一版就是这么写的，现象是"投递成功但没人醒"。
            "workspace_dir": str(worktree),
        },
        {
            "op": "run_unattended", "request_id": "un-p",
            "app_binding": {"run_id": "run-parked"},
            "message": "自己跑", "max_turns": 2,
        },
    ]
    source = _QueuedSource(requests)
    events: list[str] = []

    def collect(event_type, **payload):
        if event_type == "error" or (event_type == "result" and payload.get("request_id") == "un-p"):
            source.eof()
        if event_type != "transcript":
            return
        event = payload["event"]["event"]
        events.append(event)
        if event != "worker_parked":
            return
        if command == "stop":
            source.send({"op": "stop", "request_id": "stop-1", "author": "tester",
                         "run_id": "run-parked"})
        elif command == "message":
            source.send({"op": "interject", "request_id": "int-1", "text": "怎么样了？",
                         "author": "tester", "message_id": "m-1"})

    monkeypatch.setattr(session_driver, "next_action", parked_next_action)
    await serve_jsonl(source, collect, llm=llm)
    rechecked = any(_PROBE in (m.content or "") for messages, _ in llm.seen for m in messages)
    return events[events.index("worker_parked") + 1:], rechecked


@pytest.mark.asyncio
@pytest.mark.parametrize(("command", "observed"), [
    ("message", "user_interrupt_received"),
    ("stop", "user_stop_received"),
])
async def test_input_interrupts_an_active_park(tmp_path, monkeypatch, command, observed):
    events, rechecked = await _drive(tmp_path, monkeypatch, command)
    assert observed in events and "unattended_wake_early" in events
    assert not rechecked, "停靠被打断后不应再跑原来的复查"


@pytest.mark.asyncio
async def test_nobody_talking_still_parks(tmp_path, monkeypatch):
    # Expire the requested timer without sleeping. A stuck init, an immediate
    # recheck or a skipped wait must never count as a successful park.
    wait_for = asyncio.wait_for
    expired = []

    async def expire_park(awaitable, timeout):
        if timeout == _PARK_S:
            expired.append(timeout)
            timeout = 0
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", expire_park)
    events, rechecked = await _drive(tmp_path, monkeypatch, None)
    assert expired == [_PARK_S]
    assert "unattended_wake_early" not in events
    assert rechecked, "安静到期后应执行复查"
