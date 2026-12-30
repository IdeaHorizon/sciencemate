"""Idle collection must never act as a wall clock limit on a scientific Run."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services import harness_sessions as hs


def _session(sid="one"):
    worker = SimpleNamespace(
        alive=True, release=Mock(), signal_stop=Mock(), force_kill=Mock(),
        wait_exit=AsyncMock(return_value=True),
    )
    session = hs._ProjectHarnessSession(
        project_id="p", session_id=sid, owner_user_id="u", platform_context_hash=None,
        process=None, stderr_task=None, provider_secrets=(), spawn_token="token",
        model_binding_scope="request", channel=SimpleNamespace(usable=True, close=Mock()),
        worker=worker,
    )
    session.supports_idle_retirement = True
    session._last_use = time.monotonic() - 600
    session._rpc_locked = AsyncMock(return_value={"type": "terminated"})
    return session


@pytest.fixture
def registry(monkeypatch):
    manager = hs.HarnessSessionManager()
    session = _session()
    key = manager._key("p", "one")
    manager._sessions[key] = session
    activity = SimpleNamespace(
        state="idle", occupied=False, turn_id="", app_binding={}, spawn_token="token",
    )
    monkeypatch.setattr(hs, "read_worker_activity", lambda *_: activity)
    monkeypatch.setattr(hs.settings, "harness_session_idle_seconds", 300)
    yield manager, session, activity
    session.worker.signal_stop.assert_not_called()
    session.worker.force_kill.assert_not_called()


@pytest.mark.asyncio
async def test_only_collect_expired_confirmed_idle_workers(registry, monkeypatch):
    manager, session, activity = registry
    for field, value in (
        ("state", "parked"), ("state", "unknown"), ("state", "waiting_human"),
        ("state", "working"), ("turn_id", "adopted"), ("app_binding", {"run_id": "x"}),
        ("spawn_token", "other"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(activity, field, value)
            assert await manager.collect_idle_sessions() == 0
    with monkeypatch.context() as patch:
        patch.setattr(hs, "read_worker_activity", lambda *_: None)
        assert await manager.collect_idle_sessions() == 0
    for field, value in (
        ("paused", True), ("pause_id", "answer"), ("inflight_request_id", "rejoin"),
        ("binding", object()), ("_pending", {"req": asyncio.Queue()}),
        ("private_runtime_root", "temporary"), ("supports_idle_retirement", False),
        ("_last_use", time.monotonic()),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(session, field, value)
            assert await manager.collect_idle_sessions() == 0
    async with session.claim():
        assert await manager.collect_idle_sessions() == 0
    assert await manager.collect_idle_sessions() == 0  # freshly released
    session._last_use -= 600
    monkeypatch.setattr(hs.settings, "harness_session_idle_seconds", 0)
    assert await manager.collect_idle_sessions() == 0
    session._rpc_locked.assert_not_awaited()
    monkeypatch.setattr(hs.settings, "harness_session_idle_seconds", 300)
    assert await manager.collect_idle_sessions() == 1
    assert not manager._sessions
    assert session._rpc_locked.await_args.args[0]["op"] == "retire_idle"
    session.worker.release.assert_called_once()
    session.channel.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["retained", "unresponsive", "no_exit"])
async def test_uncertain_retirement_never_escalates_to_kill(registry, failure):
    manager, session, _ = registry
    if failure == "retained":
        session._rpc_locked.return_value = {"type": "retained"}
    elif failure == "unresponsive":
        session._rpc_locked.side_effect = hs.HarnessSessionError("timed out")
    else:
        session.worker.wait_exit.return_value = False
    assert await manager.collect_idle_sessions() == 0
    assert session.alive
    assert session._idle_retirement is None
    assert manager.has_live_runtime("p", "one")
    session.worker.release.assert_not_called()
    session.channel.close.assert_not_called()


@pytest.mark.asyncio
async def test_claim_during_disk_probe_blocks_retirement(registry, monkeypatch):
    manager, session, activity = registry
    entered, release = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def delayed_read(*_):
        loop.call_soon_threadsafe(entered.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)
        return activity

    monkeypatch.setattr(hs, "read_worker_activity", delayed_read)
    check = asyncio.create_task(manager.collect_idle_sessions())
    await asyncio.wait_for(entered.wait(), 5)
    async with session.claim():
        release.set()
        assert await asyncio.wait_for(check, 5) == 0
    session._rpc_locked.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_session_waits_for_exit_others_are_not_blocked(registry, monkeypatch):
    manager, session, _ = registry
    other = _session("two")
    other._last_use = time.monotonic()
    manager._sessions[manager._key("p", "two")] = other
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_exit(timeout):
        entered.set()
        await release.wait()
        return True

    session.worker.wait_exit.side_effect = delayed_exit
    replacement = _session()
    create = AsyncMock(return_value=replacement)
    monkeypatch.setattr(manager, "_new_session", create)
    monkeypatch.setattr(hs, "reattach_session", AsyncMock(return_value=None))

    async def lookup(sid):
        return await manager._get_or_create(
            project_id="p", session_id=sid, user=SimpleNamespace(id="u"),
            platform_context_snapshot=None, role_bindings={hs.REASONING_ROLE: object()},
            on_progress=hs._noop_callback, on_protocol_event=hs._noop_callback,
        )

    collection = asyncio.create_task(manager.collect_idle_sessions())
    await asyncio.wait_for(entered.wait(), 5)
    try:
        cancelled = asyncio.create_task(lookup("one"))
        same = asyncio.create_task(lookup("one"))
        assert await asyncio.wait_for(lookup("two"), 2) is other
        assert not same.done()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert await manager.collect_idle_sessions() == 0
        create.assert_not_awaited()
    finally:
        release.set()
    assert await collection == 1
    assert await same is replacement
    create.assert_awaited_once()
    session._rpc_locked.assert_awaited_once()


@pytest.mark.asyncio
async def test_timer_closes_an_idle_worker_and_stops_on_shutdown(registry, monkeypatch):
    from app.services import lifecycle

    manager, session, _ = registry
    stop = asyncio.Event()
    monkeypatch.setattr(lifecycle, "is_shutting_down", lambda: False)
    monkeypatch.setattr(hs.settings, "harness_session_idle_seconds", 1)
    session.worker.release.side_effect = stop.set
    await asyncio.wait_for(manager.run_idle_collector(stop), 5)
    assert stop.is_set()
    assert not manager._sessions

@pytest.mark.asyncio
async def test_lost_retirement_ack_requires_confirmation_before_reuse(registry, monkeypatch):
    manager, session, _ = registry
    session._rpc_locked.side_effect = hs.HarnessSessionError("timed out")
    assert await manager.collect_idle_sessions() == 0
    assert session._idle_exit_unconfirmed
    lookup = dict(
        project_id="p", session_id="one", user=SimpleNamespace(id="u"),
        platform_context_snapshot=None, role_bindings={hs.REASONING_ROLE: object()},
        on_progress=hs._noop_callback, on_protocol_event=hs._noop_callback,
    )
    probe = AsyncMock(return_value=None)
    monkeypatch.setattr(hs, "_probe_worker_status", probe)
    with pytest.raises(hs.HarnessSessionStaleError):
        await manager._get_or_create(**lookup)
    probe.return_value = {"spawn_token": "token", "initialized": True}
    assert await manager._get_or_create(**lookup) is session
    assert not session._idle_exit_unconfirmed
