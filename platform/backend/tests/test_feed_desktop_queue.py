"""Real OS locks, isolated DB names and offline stand-ins for long-lived workers."""

import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services.feed import desktop
from app.services.feed.scheduler import FeedCollector


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "profile", "personal")
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path}/data.db")
    monkeypatch.setattr(settings, "feed_collector_enabled", True)
    monkeypatch.setattr(settings, "feed_external_fetch_enabled", True)
    return desktop.queue_path()


def collector():
    instance = FeedCollector()
    instance.resume_saved_subscriptions = AsyncMock(return_value=False)
    for name in (
        "_run_subscriptions",
        "_run_subscription_assets",
        "_run_translations",
        "_run_projects",
        "_run_project_assets",
    ):
        setattr(instance, name, instance._stop.wait)
    return instance


@pytest.mark.asyncio
async def test_same_db_one_owner_forwards_coalesced_refresh_and_takes_over(queue):
    first, second = collector(), collector()
    try:
        await first.start_desktop()
        await second.start_desktop()
        assert first._desktop.handle and not second._desktop.handle
        second.resume_saved_subscriptions.assert_not_awaited()
        assert not first._translation_task  # empty personal install
        for _ in range(3):
            assert second.request_subscription_refresh()
            assert second.request_project_refresh()
        assert not second._subscription_task and not second._translation_task
        assert not second._project_task
        assert await first._desktop.check()
        assert first._project_task and first._subscription_task and first._translation_task
        assert first._project_wakeup.is_set() and first._subscription_wakeup.is_set()
        assert not await first._desktop.check()
        task = first._translation_task
        await first.stop()
        assert task.done()
        await second._desktop.check()
        assert second._desktop.handle
        second.resume_saved_subscriptions.assert_awaited_once()
        assert second.request_subscription_refresh() and second._translation_task
    finally:
        await second.stop()
        await first.stop()


@pytest.mark.asyncio
async def test_competing_process_exits_without_cleanup(queue, monkeypatch):
    from app.services.harness_imports import ensure_harness_importable

    root = ensure_harness_importable()
    monkeypatch.setattr(desktop, "CHECK_SECONDS", 0.02)
    script = (
        "import sys; sys.path.insert(0,sys.argv[1]); from shared.lib import filelock; "
        "h=filelock.try_hold(sys.argv[2]); assert h; print('held', flush=True); "
        "sys.stdin.readline(); import os; os._exit(0)"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(root),
        str(queue / "owner.lock"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    follower = collector()
    try:
        assert await asyncio.wait_for(process.stdout.readline(), 10) == b"held\n"
        await follower.start_desktop()
        assert follower._desktop.handle is None
        follower.request_subscription_refresh()
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 10)
        await asyncio.wait_for(follower._subscription_wakeup.wait(), 5)
        assert follower._desktop.handle is not None
        follower.resume_saved_subscriptions.assert_awaited_once()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await follower.stop()


@pytest.mark.asyncio
async def test_different_dbs_independent_and_startup_error_retries(queue, monkeypatch):
    first, second = collector(), collector()
    first.resume_saved_subscriptions.side_effect = [OSError("temporary"), True]
    try:
        await first.start_desktop()
        assert await first._desktop.check()
        monkeypatch.setattr(
            settings, "database_url", f"sqlite+aiosqlite:///{queue.parent}/other.db"
        )
        await second.start_desktop()
        assert first._desktop.handle and second._desktop.handle
        assert first._desktop.path != second._desktop.path
        assert not first._translation_task and not second._translation_task
    finally:
        await first.stop()
        await second.stop()


def test_no_shared_lease_for_in_memory_disabled_or_org(queue, monkeypatch):
    monkeypatch.setattr(settings, "profile", "org")
    assert desktop.queue_path() is None
    monkeypatch.setattr(settings, "profile", "personal")
    monkeypatch.setattr(settings, "feed_external_fetch_enabled", False)
    assert desktop.queue_path() is None
    monkeypatch.setattr(settings, "feed_external_fetch_enabled", True)
    monkeypatch.setattr(settings, "database_url", "sqlite+aiosqlite:///:memory:")
    assert desktop.queue_path() is None


@pytest.mark.asyncio
async def test_lock_failure_does_not_start_rival_workers_or_break_preference_save(
    queue, monkeypatch
):
    from app.services import harness_imports

    worker = collector()
    with monkeypatch.context() as patch:

        def unavailable(name):
            raise OSError("unavailable")

        patch.setattr(harness_imports, "harness_module", unavailable)
        assert not await worker.start_desktop()
        assert not worker.request_project_refresh()
        assert not worker._translation_task
    try:
        await worker._desktop.check()
        assert worker._desktop.handle
        worker.resume_saved_subscriptions.assert_awaited_once()
    finally:
        await worker.stop()


@pytest.mark.asyncio
async def test_interrupted_start_releases_lock_after_draining_workers(queue):
    owner, standby = collector(), collector()

    async def interrupt():
        owner.request_subscription_refresh()
        raise asyncio.CancelledError()

    owner.resume_saved_subscriptions = interrupt
    with pytest.raises(asyncio.CancelledError):
        await owner.start_desktop()
    assert owner._desktop is None and owner._translation_task is None
    try:
        await standby.start_desktop()
        assert standby._desktop.handle
    finally:
        await standby.stop()
