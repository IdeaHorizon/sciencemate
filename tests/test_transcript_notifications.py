"""Idle workers wake on a completed append. The durable cursor owns ordering."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import Mock

import pytest

from core import transcript_notifications as notices
from core.state import State
from platform_runtime import TranscriptTailer


@asynccontextmanager
async def streaming(root, active=lambda: False):
    events = asyncio.Queue()
    tail = TranscriptTailer(
        root, "first", lambda kind, **row: events.put_nowait(row), active=active
    )
    tail._drain_once = Mock(wraps=tail._drain_once)
    task = asyncio.create_task(tail.run())
    try:
        await asyncio.sleep(0)
        assert tail._drain_once.call_count == 1
        yield tail, events
    finally:
        tail.stop()
        await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_no_repeated_idle_tree_scans_and_threaded_child_append_wakes_immediately(tmp_path):
    root = tmp_path / "runs"
    state = State("run", "_orchestrator", root / "run")
    state.append_transcript("old")
    outside = State("outside", "_orchestrator", tmp_path / "other")
    child = State("child", "analysis", root / "nested" / "child")
    async with streaming(root) as (tail, events):
        outside.append_transcript("other-session")
        await asyncio.sleep(0.16)
        assert tail._drain_once.call_count == 1
        assert events.empty()
        await asyncio.to_thread(child.append_transcript, "new-child")
        row = await asyncio.wait_for(events.get(), 2)
        assert (row["event"]["event"], row["source_run_id"]) == ("new-child", "child")
        scans = tail._drain_once.call_count
        for i in range(8):
            child.append_transcript("step", i=i)
        steps = [await asyncio.wait_for(events.get(), 2) for _ in range(8)]
        assert [r["event"]["i"] for r in steps] == list(range(8))
        assert steps[0]["byte_start"] == row["byte_end"]
        assert len({r["event_id"] for r in steps}) == 8
        assert tail._drain_once.call_count == scans
        state.append_transcript("last")
    assert events.get_nowait()["event"]["event"] == "last"
    assert events.empty()


@pytest.mark.asyncio
async def test_forced_drain_owns_request_boundaries_even_with_a_queued_wakeup(tmp_path):
    state = State("root", "_orchestrator", tmp_path / "root")
    async with streaming(tmp_path) as (tail, events):
        state.append_transcript("first")
        tail.drain()
        tail.request_id = "second"
        state.append_transcript("second")
        tail.drain()
        await asyncio.sleep(0)
    assert [
        (r["request_id"], r["event"]["event"]) for r in (events.get_nowait(), events.get_nowait())
    ] == [("first", "first"), ("second", "second")]
    assert events.empty()


@pytest.mark.asyncio
async def test_external_append_is_reconciled_and_partial_record_keeps_its_cursor(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(TranscriptTailer, "ACTIVE_SWEEP_S", 0.04)
    writing = False
    async with streaming(tmp_path, lambda: writing) as (tail, events):
        writing = True
        tail.drain()
        log = tmp_path / "transcript.jsonl"
        log.write_bytes(b'{"event":"half')
        tail.drain()
        assert tail.positions[log] == 0
        assert events.empty()
        with log.open("ab") as stream:
            stream.write(b'"}\n')
        row = await asyncio.wait_for(events.get(), 2)
        assert row["event"] == {"event": "half"}
        assert row["byte_start"] == 0 and row["byte_end"] == log.stat().st_size
    assert events.empty()


@pytest.mark.asyncio
async def test_cancel_unregisters_and_wakeup_failure_cannot_break_a_write(tmp_path):
    tail = TranscriptTailer(tmp_path, "request", lambda *a, **kw: None)
    task = asyncio.create_task(tail.run())
    before = set(notices._listeners)
    await asyncio.sleep(0)
    assert len(notices._listeners) == len(before) + 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert notices._listeners == before
    state = State("child", "analysis", tmp_path / "child")
    failed = Mock(side_effect=RuntimeError("loop closed"))
    with notices.listen(failed):
        state.append_transcript("ok")
    failed.assert_called_once_with(state.transcript_path)
    assert state.transcript_path.stat().st_size > 0
