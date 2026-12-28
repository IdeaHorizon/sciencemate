"""Transient preflight and load feedback for one live session."""

import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1 import sessions
from app.schemas.session import ExecutionViewOut
from app.services import harness_sessions, run_resources
from app.services.harness_sessions import (
    AppRunBinding,
    HarnessSessionManager,
    _ProjectHarnessSession,
)
from app.services.run_resources import ResourceWatch, Usage, measure


@pytest.mark.parametrize(
    "usage,kind",
    [
        (Usage(1, 2, 100, 0), None),  # Other apps are using the machine.
        (Usage(25, 2, 100, 10), "memory"),
        (Usage(69, 2, 100, 15), None),
        (Usage(70, 2, 100, None), "memory"),
        (Usage(300, 127, 0, None), None),
        (Usage(1, 128, 0, None), "processes"),
    ],
)
def test_pressure_needs_evidence_from_this_run(usage, kind):
    assert usage.pressure() == kind


def test_sample_real_worker_does_not_double_count_detached_processes(monkeypatch):
    pid = os.getpid()
    probe = SimpleNamespace(live_job_pids=lambda run, attempt, since: [pid, pid])
    monkeypatch.setattr(run_resources, "sandbox_module", lambda: probe)
    baseline = measure(pid, "r", "")
    observed = measure(pid, "r", "a")
    assert observed.rss > 0 and observed.processes == baseline.processes >= 1


async def test_alerts_are_throttled_and_clear_on_recovery_or_loss_of_data(monkeypatch):
    watch = ResourceWatch()
    now = 100
    monkeypatch.setattr(
        run_resources, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: now)
    )
    samples = iter(
        [
            Usage(70, 1, 100, 15),
            Usage(70, 1, 100, 15),
            Usage(3, 1, 100, 15),
            Usage(1, 256, 100, 30),
            None,
            Usage(85, 1, 100, 15),
        ]
    )
    monkeypatch.setattr(run_resources, "measure", lambda *_: next(samples))
    assert await watch.notice(1, "r", "a", "en") is None
    assert await watch.notice(1, "r", "a", "en") is None
    now += 3
    alert = await watch.notice(1, "r", "a", "en")
    assert alert["kind"] == "pressure" and "70 B" in alert["message"]
    now += 3
    assert await watch.notice(1, "r", "a", "en") is None
    now += 3
    assert "256 个" in (await watch.notice(1, "r", "a", "zh"))["message"]
    now += 3
    assert await watch.notice(1, "r", "a", "en") is None
    now += 3
    assert "85 B" in (await watch.notice(1, "r", "a", "zh"))["message"]


async def test_late_or_mixed_samples_do_not_transfer_to_another_run(monkeypatch):
    watch = ResourceWatch()
    now = 100
    monkeypatch.setattr(
        run_resources, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: now)
    )
    monkeypatch.setattr(run_resources, "measure", lambda *_: Usage(1, 130, 100, 30))
    assert await watch.notice(1, "r", "a", "en") is None
    now += 3
    assert await watch.notice(1, "r2", "a2", "en") is None
    now += 30
    assert await watch.notice(1, "r2", "a2", "en") is None


async def test_preflight_from_worker_reaches_only_live_session_and_expires(monkeypatch, db_session):
    manager = HarnessSessionManager()
    data = json.dumps(
        {"type": "progress", "request_id": "req", "experiment_notice_until": time.time() + 6}
    )
    owner = _ProjectHarnessSession(
        project_id="p",
        session_id="s",
        owner_user_id="u",
        platform_context_hash=None,
        process=None,
        stderr_task=None,
        provider_secrets=[],
        channel=SimpleNamespace(read_line=AsyncMock(side_effect=[data, b""])),
        worker=SimpleNamespace(pid=123, alive=True),
    )
    owner.binding = AppRunBinding("u", "c", "r", "s", "a")
    owner._conversation_request_id = "req"
    manager._sessions[manager._key("p", "s")] = owner
    await owner._read_forever()
    monkeypatch.setattr(run_resources, "measure", lambda *_: None)
    assert await manager.resource_notice("p", "s", "other", "zh") is None
    assert await manager.resource_notice("p", "elsewhere", "r", "zh") is None
    monkeypatch.setattr(harness_sessions, "harness_session_manager", manager)
    monkeypatch.setattr(sessions, "get_session", AsyncMock(return_value=(None, None)))
    view = {"phase": "alive", "runId": "r", "canStop": True, "label": "running"}
    monkeypatch.setattr(
        sessions, "session_response", AsyncMock(return_value={"executionView": view})
    )
    monkeypatch.setattr(sessions.science_goals, "read_goal", AsyncMock(return_value=None))
    result = await sessions.session_detail("p", "s", user=None, db=db_session)
    payload = ExecutionViewOut.model_validate(result["executionView"]).model_dump(by_alias=True)
    assert payload["resourceNotice"]["kind"] == "experiment"
    assert payload["resourceNotice"]["message"] == "这次实验可能会占用较多计算资源。"
    owner.resources.before_experiment("r", time.time() - 1)
    assert await manager.resource_notice("p", "s", "r", "en") is None
    owner.resources.before_experiment("r", time.time() + 6)
    owner.execution_target = "wsl:Ubuntu"
    assert await manager.resource_notice("p", "s", "r", "en") is None


async def test_stale_worker_sample_is_discarded(monkeypatch):
    manager = HarnessSessionManager()
    owner = SimpleNamespace(
        alive=True,
        execution_target="local",
        process=SimpleNamespace(pid=123),
        binding=AppRunBinding("u", "c", "r", "s", "a"),
        resources=ResourceWatch(),
    )
    manager._sessions[manager._key("p", "s")] = owner
    monkeypatch.setattr(run_resources, "measure", lambda *_: Usage(90, 1, 100, 5))
    # A fast thread can finish before sleep(0) resumes. Hold the measured
    # warning until the worker has moved to its next run.
    sampled = asyncio.Event()
    release = asyncio.Event()
    notice = owner.resources.notice

    async def delayed_notice(*args):
        result = await notice(*args)
        sampled.set()
        await release.wait()
        assert result and result["kind"] == "pressure"
        return result

    monkeypatch.setattr(owner.resources, "notice", delayed_notice)
    observation = asyncio.create_task(manager.resource_notice("p", "s", "r", "en"))
    try:
        await asyncio.wait_for(sampled.wait(), timeout=5)
        owner.binding = AppRunBinding("u", "c", "next", "s", "b")
    finally:
        release.set()
    assert await observation is None


@pytest.mark.parametrize("pid,attempt", [(123, "retry"), (456, "a")])
async def test_resource_cache_does_not_cross_attempt_or_process(monkeypatch, pid, attempt):
    watch = ResourceWatch()
    samples = iter([Usage(90, 1, 100, 5), Usage(2, 1, 100, 80)])
    monkeypatch.setattr(run_resources, "measure", lambda *_: next(samples))
    assert (await watch.notice(123, "run", "a", "en"))["kind"] == "pressure"
    assert await watch.notice(pid, "run", attempt, "en") is None
