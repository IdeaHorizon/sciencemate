from __future__ import annotations

import asyncio
import json
from pathlib import Path
import runpy
import subprocess
import sys

import pytest

from nodes.experiment.tools import resource_manager as rm
from nodes.experiment.tools.diagnose import DiagnoseEngine
from nodes.experiment.tools.mpi_runtime import mpi_runtime_remediation, singleton_diagnosis


UCX_HCOLL_LOG = """[node01:12345] Failed to receive UCX worker address
HCOLL ERROR: failed to initialize collective component
"""


@pytest.mark.parametrize("output", [
    "rank 0 of 1\nrank 0 of 1\n",
    "rank=0 size=1 allreduce=1\nrank=0 size=1 allreduce=1\n",
    "rank 0 / size 1\nrank 0 / size 1\n",
    '{"rank": 0, "size": 1}\n{"rank": 0, "size": 1}',
])
def test_multirank_singletons_are_actionable_even_without_an_mpi_error(output):
    advice = singleton_diagnosis(output, requested_ranks=2)
    assert advice["kind"] == "mpi_singleton_worlds"
    assert "PMIx" in advice["reason"]
    assert "retry_command" not in advice


@pytest.mark.parametrize(("ranks", "output"), [
    (1, "rank 0 of 1\nrank 0 of 1"),
    (2, "rank 0 of 1"),
    (2, "rank 0 of 12\nrank 0 of 12"),
    (2, "rank=1 size=2 allreduce=2\nrank=0 size=2 allreduce=2"),
    (2, "rank 0 of 1\nrank 0 of 1\nrank 0 of 2\nrank 1 of 2"),
])
def test_no_singleton_verdict_for_serial_incomplete_or_mixed_evidence(ranks, output):
    assert singleton_diagnosis(output, requested_ranks=ranks) is None


def test_ucx_hcoll_failure_returns_a_single_openmpi_tcp_retry_recipe():
    remediation = mpi_runtime_remediation("mpirun -np 64 pw.x -in scf.in", UCX_HCOLL_LOG)

    assert remediation is not None
    assert remediation["status"] == "retry_recipe_ready"
    assert remediation["retry_limit"] == 1
    assert remediation["retry_command"] == (
        "mpirun --mca pml ob1 --mca btl tcp,self --mca coll_hcoll_enable 0 "
        "-np 64 pw.x -in scf.in"
    )
    assert "人工确认" in remediation["submission_policy"]


def test_ucx_only_without_openmpi_evidence_requires_manual_launcher_check():
    remediation = mpi_runtime_remediation("mpirun -np 64 pw.x -in scf.in", "UCX transport failed")

    assert remediation is not None
    assert remediation["status"] == "manual_retry_required"
    assert "retry_command" not in remediation


def test_diagnose_engine_labels_ucx_hcoll_as_mpi_runtime_failure():
    findings = DiagnoseEngine().analyze_output(UCX_HCOLL_LOG)["findings"]

    finding = next(item for item in findings if item["category"] == "mpi")
    assert finding["severity"] == "critical"
    assert any("coll_hcoll_enable" in item for item in finding["suggestions"])


def test_ucx_hcoll_retry_never_overwrites_existing_mca_settings():
    remediation = mpi_runtime_remediation(
        "mpirun --mca pml ucx -np 64 pw.x -in scf.in", UCX_HCOLL_LOG)

    assert remediation is not None
    assert remediation["status"] == "already_configured_or_conflicting"
    assert "retry_command" not in remediation


@pytest.fixture
def managed_job(tmp_path, monkeypatch):
    log_path = tmp_path / "job.out"
    submission = {
        "status": "success", "dry_run": False, "scheduler": "local",
        "job_id": "123", "command": "mpirun -np 64 pw.x -in scf.in",
        "output_roots": [str(tmp_path)], "scheduler_output_dir": str(tmp_path),
        "stdout_path": str(log_path), "health_contract": {},
    }

    class State:
        def list_artifacts(self, artifact_type=None):
            return ([{"id": "submission", "type": "job_submission"}]
                    if artifact_type == "job_submission" else [])

        def read_artifact(self, _artifact_id):
            return {"content": json.dumps(submission)}

    monkeypatch.setattr(rm, "_job_status_sync", lambda *_args, **_kwargs: {
        "status": "success", "raw": {"ok": True, "stdout": "NOT_RUNNING"},
    })
    return State(), submission, log_path


def test_health_check_exposes_mpi_remediation_from_managed_job_log(managed_job):
    state, submission, log_path = managed_job
    submission["stderr_path"] = submission.pop("stdout_path")
    log_path.write_text(UCX_HCOLL_LOG, encoding="utf-8")
    health = rm.probe_external_job_health(state, "local", "123")

    assert health["health_state"] == "failure_signal"
    assert health["mpi_runtime_remediation"]["status"] == "retry_recipe_ready"
    assert "--mca btl tcp,self" in health["mpi_runtime_remediation"]["retry_command"]


def test_wait_exposes_singletons_without_changing_scheduler_terminal(managed_job):
    state, submission, log_path = managed_job
    submission.update(command="bash run.sh", requested_resources={"mpi_ranks": 2})
    log_path.write_text("rank 0 of 1\nrank 0 of 1\n", encoding="utf-8")
    health = rm.probe_external_job_health(state, "local", "123")
    assert health["mpi_runtime_remediation"]["kind"] == "mpi_singleton_worlds"
    assert health["health_state"] == "failure_signal"
    assert health["scheduler_phase"] == "terminal"
    waited = asyncio.run(rm._wait_for_external_job(state, "local", "123"))
    assert waited["wait_outcome"] == "scheduler_terminal"
    assert waited["health"]["mpi_runtime_remediation"] == health["mpi_runtime_remediation"]


def test_check_is_not_a_new_gate_while_probe_can_recover(managed_job, monkeypatch):
    state, submission, log_path = managed_job
    submission["requested_resources"] = {"mpi_ranks": 2}
    log_path.write_text("rank 0 of 1\nrank 0 of 1\n", encoding="utf-8")
    monkeypatch.setattr(rm, "_scheduler_phase", lambda *_: "running")
    health = rm.probe_external_job_health(state, "local", "123")
    assert health["mpi_runtime_remediation"] is None
    assert health["health_state"] != "failure_signal"


def test_rank_evidence_can_span_streams_but_does_not_double_count_one_file(managed_job):
    state, submission, log_path = managed_job
    submission.update(requested_resources={"mpi_ranks": 2}, stderr_path=str(log_path))
    log_path.write_text("rank 0 of 1\n", encoding="utf-8")
    assert rm.probe_external_job_health(state, "local", "123")["mpi_runtime_remediation"] is None
    err = log_path.with_suffix(".err")
    submission["stderr_path"] = str(err)
    err.write_text("rank 0 of 1\n", encoding="utf-8")
    health = rm.probe_external_job_health(state, "local", "123")
    assert health["mpi_runtime_remediation"]["kind"] == "mpi_singleton_worlds"


def test_sync_launcher_alias_reports_singletons_despite_exit_zero(tmp_path, monkeypatch):
    from core.state import State
    from nodes.experiment.tools import ledger, safe_bash

    state = State.new("experiment", tmp_path)
    ledger.open_ledger(state, write=True, bootstrap=True)
    ledger.mark_bootstrap_ready(state)
    work = safe_bash.experiment_output_dir(state, "runtime", create=True)

    async def completed(*args, **kwargs):
        return {"status": "success", "returncode": 0, "stdout_tail": "rank 0 of 1\nrank 0 of 1\n"}

    monkeypatch.setattr(safe_bash, "_exec_and_log", completed)
    result = asyncio.run(safe_bash._safe_run_bash(
        state, "mpiexec.mpich -n 2 python check.py", cwd=str(work)))
    assert result["returncode"] == 0
    assert result["mpi_runtime_remediation"]["requested_ranks"] == 2


_SINGLETON = "MPI_CHECK rank=0 size=1 allreduce=1\n" * 2
_CONNECTED = "MPI_CHECK rank=1 size=2 allreduce=2\nMPI_CHECK rank=0 size=2 allreduce=2\n"


@pytest.mark.parametrize(("first", "rc", "second", "expected"), [
    (_CONNECTED, 0, None, 0),
    (_SINGLETON, 0, _CONNECTED, 0),
    (_SINGLETON, 0, _SINGLETON, 1),
    (_SINGLETON, 1, None, 1),
    (_CONNECTED.replace("rank=1", "rank=0"), 0, None, 1),
    (_CONNECTED.replace("allreduce=2", "allreduce=1"), 0, None, 1),
    (_CONNECTED.splitlines()[0], 0, None, 1),
])
def test_probe_retries_only_confirmed_singletons(monkeypatch, capsys, first, rc, second, expected):
    probe = Path(__file__).parents[1] / "skills/hpc-build/validation/mpi_probe.py"
    main = runpy.run_path(str(probe))["main"]
    launched = []

    def run(argv, **kwargs):
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "Test MPI", "")
        launched.append(argv)
        assert argv[1:3] == ["-n", "2"]
        if len(launched) == 1:
            return subprocess.CompletedProcess(argv, rc, first)
        return subprocess.CompletedProcess(argv, 0, second)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr(sys, "argv", [str(probe), "--launcher", "primary", "--alternate", "other"])
    assert main() == expected
    assert [argv[0] for argv in launched] == (["primary", "other"] if second else ["primary"])
    log = capsys.readouterr().out
    assert first in log
    if second:
        assert launched[0][1:] == launched[1][1:]
        assert second in log
    if expected == 0:
        assert singleton_diagnosis(log, requested_ranks=2) is None
