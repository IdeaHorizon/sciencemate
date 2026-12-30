"""Only a durable, settled session can give up its worker."""
import asyncio
import io
import json

import pytest

from core import conversation_store
from platform_runtime import PlatformSession, serve_jsonl
from tests.test_platform_runtime import _FakeLLM
from tests.test_work_needs_a_watcher import _done, _until, _WatchedSource


def _init(tmp_path):
    return {
        "op": "init", "request_id": "init", "tenant_id": "test",
        "project_id": "test", "session_id": "one", "home_dir": str(tmp_path / "home"),
        "state_dir": str(tmp_path / "runs"),
    }


async def _serve(requests, llm):
    events = []
    reason = await serve_jsonl(
        io.StringIO("".join(json.dumps(request) + "\n" for request in requests)),
        lambda kind, **payload: events.append(dict(type=kind, **payload)),
        llm=llm,
    )
    assert not [e for e in events if e["type"] == "error"]
    return reason, events


@pytest.mark.asyncio
async def test_idle_exit_restores_messages_and_usage_once(tmp_path):
    init = _init(tmp_path)
    reason, events = await _serve([
        init,
        {"op": "turn", "request_id": "a", "message": "first-study"},
        {"op": "retire_idle", "request_id": "collect"},
    ], _FakeLLM([_done("first-findings")]))
    assert reason == "idle_timeout"
    assert events[0]["supports_idle_retirement"] is True
    assert events[-1]["type"] == "terminated"
    assert events[-1]["reason"] == reason
    llm = _FakeLLM([_done("second-findings")])
    _, events = await _serve([
        init, {"op": "turn", "request_id": "b", "message": "continue-study"},
    ], llm)
    result = next(e["data"] for e in events if e["type"] == "result")
    assert result["tokens_used"] == 14
    messages = llm.seen[0][0]
    assert sum("first-findings" in str(m.content) for m in messages) == 1
    assert sum(m.role == "user" and m.content == "first-study" for m in messages) == 1


@pytest.mark.asyncio
async def test_snapshot_failure_retains_worker_and_accepts_a_turn(tmp_path, monkeypatch):
    save = conversation_store.save_conversation

    def fail(*args):
        monkeypatch.setattr(conversation_store, "save_conversation", save)
        raise OSError("no room")

    monkeypatch.setattr(conversation_store, "save_conversation", fail)
    reason, events = await _serve([
        _init(tmp_path), {"op": "retire_idle", "request_id": "collect"},
        {"op": "turn", "request_id": "a", "message": "keep-going"},
    ], _FakeLLM([_done("done")]))
    assert reason == "eof"
    assert any(e["type"] == "retained" and e["reason"] == "OSError" for e in events)
    assert any(e["type"] == "result" and e["data"]["status"] == "completed" for e in events)


@pytest.mark.asyncio
async def test_queued_and_waiting_turns_are_never_drained_by_idle_collection(tmp_path):
    entered = asyncio.Event()
    gate = asyncio.Event()
    source = _WatchedSource([
        _init(tmp_path), {"op": "turn", "request_id": "a", "message": "wait"},
        {"op": "retire_idle", "request_id": "queued"},
    ])

    class Waiting(_FakeLLM):
        async def chat(self, *args, **kwargs):
            entered.set()
            await gate.wait()
            return await super().chat(*args, **kwargs)

    events = []
    task = asyncio.create_task(serve_jsonl(
        source, lambda event_type, **data: events.append((event_type, data.get("request_id"))),
        llm=Waiting([_done("done")]),
    ))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        assert ("retained", "queued") in events
        source.send({"op": "retire_idle", "request_id": "waiting"})
        assert await _until(lambda: ("retained", "waiting") in events)
        assert not task.done()
        gate.set()
        assert await _until(lambda: ("result", "a") in events)
        source.send({"op": "retire_idle", "request_id": "settled"})
        assert await asyncio.wait_for(task, 10) == "idle_timeout"
        assert events.count(("result", "a")) == 1
    finally:
        gate.set()
        source.eof()
        await task


@pytest.mark.asyncio
async def test_private_state_and_live_children_cannot_be_retired(tmp_path, monkeypatch):
    source = _WatchedSource([_init(tmp_path)])
    sessions = []
    original = PlatformSession.start

    async def start(self):
        await original(self)
        sessions.append(self)

    monkeypatch.setattr(PlatformSession, "start", start)
    task = asyncio.create_task(serve_jsonl(source, lambda *a, **kw: None, llm=_FakeLLM([])))
    try:
        assert await _until(lambda: bool(sessions))
        session = sessions[0]
        for key in ("state_persistent", "state_bound", "lock_held", "conversation_loaded"):
            with monkeypatch.context() as m:
                m.setitem(session._report.capabilities, key, False)
                assert not session.prepare_idle_exit()
        child = session.state.execution.create_task(asyncio.sleep(60))
        try:
            assert not session.prepare_idle_exit()
            assert not child.done()
        finally:
            child.cancel()
            await asyncio.gather(child, return_exceptions=True)
        session._suppress_terminal_result = True
        assert not session.prepare_idle_exit()
        session._suppress_terminal_result = False
        assert session.prepare_idle_exit()
    finally:
        source.eof()
        await task
