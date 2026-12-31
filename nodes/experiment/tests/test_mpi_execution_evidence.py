"""Use real settlement, finish and completion hooks. MPI output here is a fixture."""
import asyncio

import pytest

from core.task_outcome import record_task_outcome, task_outcome
from nodes.experiment.tests.test_060_core_completion_handoff import _finalize
from nodes.experiment.tests.test_060_natural_task_verification import _state
from nodes.experiment.tools import capture, delivery_transaction, finish, job_settlement, ledger
from nodes.experiment.tools.mpi_runtime import assess_world, job_world, world_observation
from nodes.experiment.tools.task_criteria import mpi_condition


def _rows(n):
    return b"".join(f"MPI_CHECK rank={r} size={n} allreduce={n}\n".encode() for r in reversed(range(n)))


def _condition(text):
    return mpi_condition({"text": text})


EXACT = "必须恰好使用 4 个 MPI 进程，运行应用并记录结果。"


@pytest.mark.parametrize("text", [
    "调查能否使用4个MPI进程。", "不用4个MPI进程。", "最多4个CPU，每进程两个线程。",
    "如果能使用4个MPI进程则运行。", "使用4个MPI进程或者2个MPI进程。",
    "Use 4 MPI ranks if available.", "Check whether 4 MPI processes work.",
    "Report 'use 4 MPI ranks'.", "install MPI", "mpirun -np 4 app", "测试文件内容",
])
def test_does_not_invent_a_directive(text):
    assert _condition(text) is None


@pytest.mark.parametrize("payload", [
    _rows(1) * 4, _rows(2) * 2, _rows(2) + _rows(4), _rows(4).splitlines()[0],
    _rows(4).replace(b"rank=2", b"rank=1"), _rows(4).replace(b"allreduce=4", b"allreduce=1"),
    _rows(4) + b"MPI_CHECK rank=oops", b"PMI_SIZE=4\nrank 0 of 4",
    _rows(4) + b"MPI probe: connected", b"Launcher exit: 0\n" + _rows(4),
    pytest.param(b"MPI_CHECK rank=0 size=" + b"9" * 8000 + b" allreduce=1", id="invalid-size"),
    pytest.param(b" " * 1048576 + _rows(4), id="oversize"),
])
def test_probe_incomplete_or_duplicate_ranks_cannot_certify_a_payload(payload):
    assert not world_observation(payload).get("world_size")


def _settled(tmp_path, text, payload, requested=4):
    state = _state(tmp_path, task=text)
    led = ledger.open_ledger(state, write=True)
    stdout = state.root / "runtime.out"
    job = dict(scheduler="local", job_id="123", submission_nonce="a", stdout_path=str(stdout),
               requested_resources={"mpi_ranks": requested})
    led.append("intent", nonce="a", scheduler="local", requested_resources=job["requested_resources"],
               output_root=str(state.root))
    led.append("submission_attempted", nonce="a", scheduler="local",
               output_baseline=job_settlement.capture_submission_outputs(state, "a"))
    led.append("job_bound", nonce="a", scheduler="local", external_id="123")
    stdout.write_bytes(payload)
    evidence = {"source": "native_job_record", "sandbox_status": "exited", "exit_code": 0}
    result = job_settlement.settle_terminal(state, job, evidence=evidence)
    assert result["settled"] and result["exit_code"] == 0
    return state, job, evidence, result


@pytest.mark.parametrize("task,n,expected", [
    (EXACT, 2, "partial"), (EXACT, 4, "success"), ("最多使用 4 个 MPI 进程，运行应用。", 2, "success"),
    ("使用4个MPI进程运行WRF，模拟30天。", 2, "partial"), ("使用至少 4 个 MPI 进程。", 2, "partial"),
    ("Use exactly 4 MPI processes.", 2, "partial"), ("Use up to 4 MPI ranks.", 2, "success"),
    ("Use at most 2 MPI ranks.", 4, "partial"), ("Run with at least 2 MPI ranks.", 4, "success"),
    ("Use 4 MPI ranks at most.", 2, "success"), ("Run WRF with 4 MPI processes.", 2, "partial"),
    ("使用4个MPI进程运行WRF，检查结果是否非空。", 2, "partial"),
    ("请运行 WRF，必须使用4个MPI进程。", 2, "partial"),
    ("调查 MPI 能否正常运行。", 2, "success"), ("Report runtime configuration.", 2, "success"),
])
def test_frozen_directive_not_the_request_or_summary(tmp_path, task, n, expected):
    state, job, evidence, settled = _settled(tmp_path, task, _rows(n))
    assert settled["mpi_world"]["world_size"] == n
    assert ("mpi_notice" in settled) == (n != 4)
    # Later edits cannot alter a settled stream or repair a previous mismatch.
    (state.root / "runtime.out").write_bytes(_rows(4))
    again = job_settlement.settle_terminal(state, job, evidence=evidence)
    assert again["already"] and again["mpi_world"] == settled["mpi_world"]
    state.hook_state["node_inputs"]["experiment_spec"] = "Use 2 MPI ranks."
    result = asyncio.run(finish._finish_for_model(state, outcome="success", summary="4 processes: success"))
    assert result["outcome"] == expected
    assert task_outcome(state)["outcome"] == expected
    if expected == "partial":
        assert result["evidence_scope"]["execution_condition"]["actual"] == n
        assert str(n) in result["sealed_summary"]
    assert _finalize(state)["node_task_outcome"]["outcome"] == expected


@pytest.mark.parametrize("data", [b"", _rows(1) * 4, _rows(4) + b"MPI probe: connected"])
def test_unproven_world_is_not_a_failure_or_a_success(tmp_path, data):
    state, *_ = _settled(tmp_path, EXACT, data)
    result = asyncio.run(finish._finish_for_model(state, outcome="success", summary="4 MPI ranks"))
    assert result["outcome"] == "partial"
    assert result["evidence_scope"]["execution_condition"]["status"] == "unverified"
    assert delivery_transaction.read_manifest(state)["delivery"]["execution_status"] == "attempted"


def test_direct_exit_limits_an_unsupported_claim_but_does_not_generate_a_report(tmp_path):
    state, *_ = _settled(tmp_path, EXACT, _rows(2))
    record_task_outcome(state, "success", detail="done", reported_by="test")
    result = _finalize(state)
    assert result["node_task_outcome"]["outcome"] == "partial"
    assert result["completion_admission"]["facts"]["execution_condition"]["actual"] == 2
    assert delivery_transaction.read_manifest(state) is None


def test_capture_is_bound_to_fresh_local_stdout(tmp_path):
    path = tmp_path / "app.out"
    path.write_bytes(_rows(4))
    job = dict(scheduler="local", stdout_path=str(path), requested_resources={"mpi_ranks": 4})
    pair = {"after": capture.identity(path)}
    diff = {"created": [str(path)], "identities": {str(path): pair}}
    assert job_world(job, diff)["world_size"] == 4
    assert not job_world(dict(job, scheduler="slurm"), diff)
    assert not job_world(job, dict(diff, created=[], modified=[str(path)]))
    assert not job_world(job, dict(diff, overlapping_actions=["other"]))
    path.write_bytes(_rows(2))
    assert not job_world(job, diff)


def test_mixed_attempts_need_actual_producer_binding():
    attempts = [dict(kind="job_terminal", derived_state="COMPLETED", exit_code=0,
                     output_observation=f"job-{n}", mpi_world=world_observation(_rows(n))) for n in (2, 4)]
    def assess(producer, required):
        checks = [{"required": required, "passed": True, "evidence": {"producers": [producer]}}]
        return assess_world(_condition(EXACT), attempts, checks)["status"]
    assert assess("job-4", False) == "unverified"
    assert assess("job-2", True) == "mismatch"
    assert assess("job-4", True) == "matched"
    assert assess("job-other", True) == "unverified"
    for kind in ["delivery_object", "file"]:
        checks = [{"required": True, "passed": True, "assessment_kind": kind,
                   "evidence": {"producers": ["job-other", "job-4"]}}]
        assert assess_world(_condition(EXACT), attempts[1:], checks)["status"] == "unverified"


def test_synchronous_world_does_not_borrow_an_auxiliary_check():
    rows = [{"kind": "action_started", "action_id": "a", "tool": "safe_run_bash", "effect_class": "experiment"},
            {"kind": "action_settled", "action_id": "a", "exit_code": 0, "mpi_world": world_observation(_rows(2))},
            {"kind": "action_started", "action_id": "b", "tool": "finish.check", "effect_class": "experiment"},
            {"kind": "action_settled", "action_id": "b", "exit_code": 0, "mpi_world": world_observation(_rows(4))}]
    assert assess_world(_condition(EXACT), rows)["status"] == "mismatch"


@pytest.mark.parametrize("size,stdout,expected", [
    (4, b"", "matched"), (2, b"", "mismatch"), (4, _rows(2), "unverified"),
    (4, _rows(1) * 4, "unverified"), (4, _rows(4), "matched"),
])
def test_formal_output_must_agree_with_the_same_application(size, stdout, expected):
    rows = [{"kind": "intent", "nonce": "x", "requested_resources": {"mpi_ranks": 4}},
            {"kind": "job_terminal", "nonce": "x", "derived_state": "COMPLETED", "exit_code": 0,
             "output_observation": "job-x", "mpi_world": world_observation(stdout)}]
    checks = [{"name": "f", "passed": True, "required": True,
               "evidence": {"producers": ["job-x"], "content_verification": {"matched_pointers": ["/world_size"]}}}]
    formal = [{"kind": "file", "id": "f", "required": True, "json_equals": {"/world_size": size}}]
    assert assess_world(_condition(EXACT), rows, checks, formal)["status"] == expected
    if not stdout:
        assert assess_world(_condition(EXACT), rows, checks)["status"] == "unverified"
