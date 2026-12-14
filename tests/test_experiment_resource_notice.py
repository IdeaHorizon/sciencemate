"""Only a real high-resource experiment dispatch emits a nonblocking hint."""

import time
from types import SimpleNamespace

import pytest

from core import agent_loop, execution_target
from platform_runtime import PlatformSession, _large_experiment


@pytest.mark.parametrize(
    "args,expected",
    [
        ({"gpus": 1}, False),
        ({"dry_run": True, "gpus": 1}, False),
        ({"dry_run": False, "memory_gb": 4}, False),
        ({"dry_run": False, "gpus": 1}, True),
        ({"dry_run": False, "memory_gb": 8}, True),
        ({"dry_run": False, "mpi_ranks": 2, "cpus_per_rank": 2}, True),
        ({"dry_run": False, "gpus": 1, "scheduler": "slurm"}, False),
        ({"dry_run": False, "memory_gb": 32, "resource_id": "remote"}, False),
    ],
)
def test_requested_allocation(args, expected):
    assert _large_experiment("submit_job", args) is expected


def test_experiment_hint_does_not_block_or_repeat(monkeypatch, tmp_path):
    calls = []
    session = PlatformSession(
        {
            "request_id": "req",
            "tenant_id": "t",
            "project_id": "p",
            "session_id": "s",
            "home_dir": tmp_path,
        },
        lambda kind, **payload: calls.append((kind, payload)),
    )
    session._app_binding = {"run_id": "current"}
    monkeypatch.setattr(agent_loop, "_PROGRESS_SINK", session._tool_progress)
    monkeypatch.setattr(execution_target, "current", lambda: execution_target.parse("local"))
    state = SimpleNamespace(node_type="literature", run_id="child", depth=1)

    def send(profile):
        return agent_loop._emit_progress(
            state, "safe_execute_python", {"resource_profile": profile}
        )

    send("large")
    state.node_type = "experiment"
    send("standard")
    assert len(calls) == 2 and all("experiment_notice_until" not in x for _, x in calls)
    assert send("xlarge") is None
    kind, payload = calls[-1]
    assert kind == "progress" and payload["request_id"] == "req"
    assert time.time() < payload["experiment_notice_until"] <= time.time() + 10
    for run in ("other", "child"):
        state.run_id = run
        agent_loop._emit_progress(state, "submit_job", {"gpus": 1, "dry_run": False})
    assert ["experiment_notice_until" in payload for _, payload in calls[-2:]] == [True, False]
