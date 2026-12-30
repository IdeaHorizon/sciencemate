"""Run-level resource budget enforcement & reconciliation (RFC §3.8 & D10, #1181)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from core import resource_budget
from core.state import State


def _transcript_events(state: State) -> list[dict]:
    if not state.transcript_path.exists():
        return []
    return [json.loads(line) for line in state.transcript_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_concurrent_jobs_budget_exhausts_without_blocker_and_recovers_after_release(tmp_path):
    state = State.new("experiment", tmp_path)
    budget = resource_budget.declare(state, {"concurrent_jobs": 1, "core_hours": 10.0, "disk_bytes": 1024})
    assert budget == resource_budget.RunBudget(concurrent_jobs=1, core_hours=10.0, disk_bytes=1024)

    # First reservation succeeds
    assert resource_budget.reserve(
        state, job_key="job-1", cores=2, walltime_hours=1.0, disk_bytes=256, source="test"
    ) is None
    # Idempotent on same job_key
    assert resource_budget.reserve(
        state, job_key="job-1", cores=2, walltime_hours=1.0, disk_bytes=256, source="test"
    ) is None

    # Second concurrent job exhausts concurrent_jobs without mutating core_hours/disk_bytes or blocking run
    exhausted = resource_budget.reserve(
        state, job_key="job-2", cores=4, walltime_hours=1.0, disk_bytes=512, source="test"
    )
    assert exhausted is not None
    assert exhausted["status"] == "budget_exhausted"
    assert exhausted["error_code"] == "budget_exhausted"
    assert exhausted["budget_exhausted"] is True
    assert exhausted["kind"] == "concurrent_jobs"
    assert exhausted["limit"] == 1
    assert exhausted["used"] == 1
    assert exhausted["requested"] == 1
    assert exhausted["side_effects"] == "none"
    assert not state.hook_state.get("blockers")

    # Verify zero partial charge from rejected job-2
    snap = resource_budget.usage(state)
    assert snap["active_jobs"] == 1
    assert snap["used_core_hours"] == 2.0
    assert snap["used_disk_bytes"] == 256

    # Release job-1 -> job-2 now succeeds
    reconciled = resource_budget.release(state, job_key="job-1", actual_core_hours=1.5, actual_disk_bytes=128)
    assert reconciled["active_jobs"] == 0
    assert reconciled["used_core_hours"] == 1.5
    assert reconciled["used_disk_bytes"] == 128

    assert resource_budget.reserve(
        state, job_key="job-2", cores=4, walltime_hours=1.0, disk_bytes=512, source="test"
    ) is None
    events = [e["event"] for e in _transcript_events(state)]
    assert "budget_declared" in events
    assert "budget_charged" in events
    assert "budget_exhausted" in events
    assert "budget_reconciled" in events


def test_core_hours_and_disk_bytes_limits_and_abort_refund(tmp_path):
    state = State.new("experiment", tmp_path)
    resource_budget.declare(state, {"concurrent_jobs": 4, "core_hours": 2.0, "disk_bytes": 500})

    # Exceeds core_hours -> rejected atomically
    ex_ch = resource_budget.reserve(state, job_key="big-ch", cores=4, walltime_hours=1.0, disk_bytes=100)
    assert ex_ch and ex_ch["kind"] == "core_hours"
    assert resource_budget.usage(state)["active_jobs"] == 0
    assert resource_budget.usage(state)["used_disk_bytes"] == 0

    # Exceeds disk_bytes -> rejected atomically
    ex_disk = resource_budget.reserve(state, job_key="big-disk", cores=1, walltime_hours=0.5, disk_bytes=600)
    assert ex_disk and ex_disk["kind"] == "disk_bytes"
    assert resource_budget.usage(state)["used_core_hours"] == 0.0

    # Reserve and abort -> full refund
    assert resource_budget.reserve(state, job_key="aborted-job", cores=2, walltime_hours=0.5, disk_bytes=200) is None
    assert resource_budget.usage(state)["used_core_hours"] == 1.0
    resource_budget.release(state, job_key="aborted-job", aborted=True)
    snap = resource_budget.usage(state)
    assert snap["active_jobs"] == 0
    assert snap["used_core_hours"] == 0.0
    assert snap["used_disk_bytes"] == 0


def test_budget_shared_across_parent_child_and_thread_safe(tmp_path):
    parent = State.new("_orchestrator", tmp_path)
    child = State.new("experiment", tmp_path)
    resource_budget.declare(parent, {"concurrent_jobs": 2})
    resource_budget.inherit(child, parent)

    def try_reserve(i: int):
        return resource_budget.reserve(child, job_key=f"j-{i}", cores=1, walltime_hours=0.1)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(try_reserve, range(6)))

    succeeded = [r for r in results if r is None]
    exhausted = [r for r in results if r is not None and r.get("status") == "budget_exhausted"]
    assert len(succeeded) == 2
    assert len(exhausted) == 4
    assert resource_budget.usage(parent)["active_jobs"] == 2


def test_dispatch_and_reassessment_keep_reservations_and_cannot_expand_an_active_run(tmp_path):
    from types import SimpleNamespace

    import platform_runtime
    from core import offline_resources

    state = State.new("_orchestrator", tmp_path)
    session = SimpleNamespace(state=state)
    platform_runtime._apply_request_scope(session, {"resource_budget": {"core_hours": 16}})
    child = State.new("experiment", tmp_path)
    resource_budget.inherit(child, state)
    assert resource_budget.reserve(child, job_key="j", cores=2, walltime_hours=3) is None
    for cap in [12, 24]:
        platform_runtime._apply_request_scope(session, {"resource_budget": {"core_hours": cap}})
        assert offline_resources.snapshot(state)["jobs"]["budget_remaining"]["core_hours"] == 6
    exhausted = resource_budget.reserve(child, job_key="j2", cores=4, walltime_hours=2)
    assert exhausted and exhausted["kind"] == "core_hours"
