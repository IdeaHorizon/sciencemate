"""Real detached processes: replay, reconnect, cancellation, logs and transfers."""

import base64
import hashlib
import json
import os
import runpy
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

AGENT = Path(__file__).resolve().parents[1] / "core" / "_ssh_agent.py.in"
pytestmark = pytest.mark.skipif(os.name != "posix", reason="Supervisor runs on the POSIX server")


@pytest.fixture
def remote(tmp_path):
    def call(action, **values):
        request = dict(action=action, project_id="test-project", resource_id="resource-1", **values)
        if action in ("submit", "exec"):
            request.setdefault("job_id", uuid4().hex)
            request["agent_source"] = AGENT.read_text()
        response = subprocess.run(
            [sys.executable, "-I", str(AGENT)],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            env={**os.environ, "HOME": str(tmp_path)},
            timeout=15,
        )
        assert response.returncode == 0, response.stderr
        return json.loads(response.stdout)

    return call


def terminal(remote, job_id, timeout=10):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        job = remote("status", job_id=job_id)
        if job.get("state") not in ("launching", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError("Job never reached a terminal state")


def test_status_reads_the_completed_receipt_when_the_supervisor_exits_during_poll(tmp_path, monkeypatch):
    agent = runpy.run_path(str(AGENT))
    running = {"state": "running", "supervisor_pid": 123, "supervisor_identity": "old-process"}
    record = tmp_path / "record.json"
    agent["write_json"](record, running)

    def complete_then_exit(pid):
        agent["write_json"](record, {**running, "state": "succeeded", "exit_code": 0})
        return None

    read_job = agent["read_job"]
    monkeypatch.setitem(read_job.__globals__, "identity", complete_then_exit)
    assert read_job(tmp_path)["state"] == "succeeded"


@pytest.mark.skipif(not hasattr(os, "sched_setaffinity"), reason="Linux CPU affinity")
def test_running_cpu_snapshot_follows_worker_threads_only_within_job(remote):
    import shlex

    key = uuid4().hex
    script = """
import os, threading, subprocess, time
os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
def start():
    subprocess.run(["python3", "-c", "while True: pass"])
workers = [threading.Thread(target=start) for _ in range(2)]
for worker in workers:
    worker.start()
for worker in workers:
    worker.join()
"""
    params = dict(job_id=key, command="exec python3 -c " + shlex.quote(script), timeout=15)
    remote("submit", **params)
    try:
        for action in ("status", "lookup"):
            until = time.monotonic() + 5
            while True:
                job = remote(action, **(params if action == "lookup" else dict(job_id=key)))
                sample = job.get("cpu_activity", {})
                if sample.get("sampled_threads", 0) >= 5 and sample.get("runnable_threads") == 2:
                    break
                if time.monotonic() >= until:
                    break
                time.sleep(0.05)
            assert sample["sampled_threads"] >= 5
            assert sample["runnable_threads"] == 2
            assert sample["eligible_logical_cpus_for_runnable_threads"] == 1
        assert "cpu_activity" not in remote("jobs")["jobs"][0]
        assert "error" in remote("lookup", **{**params, "command": "false"})
    finally:
        remote("cancel", job_id=key)
    assert "cpu_activity" not in terminal(remote, key)


def test_cpu_snapshot_optional_and_identity_bound(monkeypatch):
    observe = runpy.run_path(str(AGENT))["with_cpu_activity"]
    monkeypatch.setattr(
        os, "sched_getaffinity", lambda tid: pytest.fail("unverified process"), raising=False
    )
    for state, token in [("running", None), ("running", "other-boot"), ("succeeded", "token")]:
        record = dict(state=state, pid=os.getpid(), process_identity=token)
        assert observe(record) is record


def test_reconnect_and_replay_do_not_duplicate_a_job(remote):
    key = uuid4().hex
    command = "echo one >> count.txt; sleep .3; printf done > result.txt; echo finished"
    first = remote("submit", command=command, job_id=key)
    assert first["job_id"] == key
    repeated = remote("submit", command=command, job_id=key)
    assert repeated["request_digest"] == first["request_digest"]
    final = terminal(remote, key)
    assert final["state"] == "succeeded" and final["exit_code"] == 0
    assert "finished" in final["stdout"]
    assert base64.b64decode(remote("get", path="count.txt")["content_base64"]) == b"one\n"
    assert base64.b64decode(remote("get", path="result.txt")["content_base64"]) == b"done"
    assert len(remote("jobs")["jobs"]) == 1
    conflict = remote("submit", command="echo different", job_id=key)
    assert "different command" in conflict["error"]


@pytest.mark.parametrize("original_manifest", [None, "a" * 64])
def test_submission_key_cannot_be_rebound_to_changed_inputs(remote, original_manifest):
    key = uuid4().hex
    request = dict(job_id=key, command="cat input.txt >> observed.txt")
    if original_manifest is not None:
        request["input_manifest_sha256"] = original_manifest

    def put_input(content):
        remote("put", path="input.txt", content_base64=base64.b64encode(content).decode())

    put_input(b"version one\n")
    first = remote("submit", **request)
    assert terminal(remote, key)["state"] == "succeeded"
    assert first.get("input_manifest_sha256") == original_manifest
    if original_manifest is None:
        legacy_identity = dict(command=request["command"], cwd=first["cwd"], timeout=86400, environment={})
        assert first["request_digest"] == hashlib.sha256(
            json.dumps(legacy_identity, sort_keys=True).encode()
        ).hexdigest()

    put_input(b"version two\n")
    replay = remote("submit", **request)
    assert replay["job_id"] == key and replay["request_digest"] == first["request_digest"]
    conflict = remote("submit", **{**request, "input_manifest_sha256": "b" * 64})
    assert conflict["error_code"] == "input_manifest_conflict"
    assert conflict["existing_input_manifest_sha256"] == original_manifest
    if original_manifest is not None:
        missing_manifest = remote("submit", job_id=key, command=request["command"])
        assert missing_manifest["error_code"] == "input_manifest_conflict"

    final = remote("status", job_id=key)
    assert final["request_digest"] == first["request_digest"]
    assert final.get("input_manifest_sha256") == original_manifest
    assert len(remote("jobs")["jobs"]) == 1
    assert base64.b64decode(remote("get", path="observed.txt")["content_base64"]) == b"version one\n"

    new_key = uuid4().hex
    new_job = remote(
        "submit", job_id=new_key, command=request["command"], input_manifest_sha256="b" * 64
    )
    assert new_job["job_id"] == new_key and new_job["request_digest"] != first["request_digest"]
    assert terminal(remote, new_key)["state"] == "succeeded"
    assert base64.b64decode(remote("get", path="observed.txt")["content_base64"]) == (
        b"version one\nversion two\n"
    )


def test_cancel_and_timeout_terminate_managed_jobs(remote):
    job = remote("submit", command="echo started; sleep 60")
    cancelled = remote("cancel", job_id=job["job_id"])
    assert cancelled["state"] == "cancelled"
    assert terminal(remote, job["job_id"])["state"] == "cancelled"
    failed = remote("exec", command="echo failure >&2; exit 7")
    assert failed["state"] == "failed" and failed["exit_code"] == 7
    assert "failure" in failed["stderr"]
    timed_out = remote("exec", command="sleep 30", timeout=0.1)
    assert timed_out["state"] == "timed_out"


def test_binary_transfer_checksums_and_bounded_logs(remote):
    content = bytes(range(256)) * 4
    put = remote("put", path="a folder/file.bin", content_base64=base64.b64encode(content).decode())
    get = remote("get", path=put["path"])
    assert get["sha256"] == put["sha256"]
    assert base64.b64decode(get["content_base64"]) == content
    result = remote("exec", command="python3 -c \"print('x' * 3000000)\"")
    assert result["state"] == "succeeded"
    assert result["logs_truncated"] is True
    assert len(result["stdout"]) <= 32768
    assert Path(result["stdout_path"]).stat().st_size <= 2 * 1024 * 1024


def test_status_rejects_path_traversal_and_invalid_requests(remote):
    assert "Invalid job ID" in remote("status", job_id="../other-project")["error"]
    assert "Timeout" in remote("exec", command="echo no", timeout=-1)["error"]
