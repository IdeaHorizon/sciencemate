"""Saving an experiment report and releasing a running process are independent operations."""
import asyncio

import pytest

from core.completion import CompletionContext
from core.loader import load_harness
from nodes.experiment.completion_admission import experiment_completion_admission
from nodes.experiment.tests.test_060_finish_model_receipt import _state
from nodes.experiment.tools import delivery_transaction, finish, ledger


def admission(state):
    return experiment_completion_admission(
        CompletionContext(load_harness("experiment"), state, [], 1, False), None)


@pytest.mark.parametrize("requested", ["success", "partial", "blocked"])
def test_report_is_saved_once_while_scheduler_owns_live_job(tmp_path, requested):
    state = _state(tmp_path)
    led = ledger.open_ledger(state, write=True)
    led.append("intent", nonce="original", scheduler="slurm", output_root="data")
    led.append("job_bound", nonce="original", external_id="112")
    fields = dict(outcome=requested, summary="The calculation has not yet returned its final sample.")
    if requested == "blocked":
        fields["blocker"] = {"summary": "Waiting on the original job."}
    receipt = asyncio.run(finish._finish(state, **fields))
    assert receipt["status"] == "success"
    assert receipt["outcome"] == ("partial" if requested == "success" else requested)
    assert receipt["delivery"]["external_job_refs"][0]["external_id"] == "112"
    assert asyncio.run(finish._finish(state, **fields))["closure_id"] == receipt["closure_id"]
    assert delivery_transaction.read_manifest(state)["revision"] == 1
    assert admission(state).disposition == "suspend"
    led.append("job_terminal", nonce="original", derived_state="COMPLETED", exit_code=0)
    assert admission(state).disposition == "allow"
    assert len([r for r in led.records() if r["kind"] == "finish"]) == 1


@pytest.mark.parametrize("overlap", [True, False])
def test_incomplete_file_write_limits_only_the_target_it_could_change(tmp_path, overlap):
    from nodes.experiment.tests.test_v3_finish_reports_child_obligation_effect import _operation_run
    from nodes.experiment.tools import action_boundary, safe_bash

    state, output = _operation_run(tmp_path)
    assert asyncio.run(safe_bash._safe_write_file(state, path=str(output), content="real sample"))["status"] == "success"
    uncertain = output if overlap else output.with_name("notes.txt")
    handle = action_boundary.begin(state, tool="safe_write_file", effect_class=action_boundary.SUPPORT,
                                   output_candidates=[uncertain])
    result = asyncio.run(finish._finish(state, outcome="success", summary="Built the required output.",
                                        deliverables=[{"path": str(output)}]))
    assert (result["status"], result["outcome"]) == ("success", "partial" if overlap else "success"), result
    assert any(c.get("action") == handle.action_id for c in result["contradictions"]) == overlap
    assert admission(state).disposition == "allow"


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable_on_read", [None, 1, 2])
async def test_wait_observes_the_original_scheduler_job_and_never_invokes_the_model(tmp_path, monkeypatch, unavailable_on_read):
    from core import completion_driver
    from core.agent_loop import LoopResult
    from nodes.experiment import completion_admission, hooks  # registers the production provider
    from nodes.experiment.tools import resource_manager

    state = await asyncio.to_thread(_state, tmp_path)
    led = ledger.open_ledger(state, write=True)
    led.append("intent", nonce="original", scheduler="slurm", output_root="data")
    led.append("job_bound", nonce="original", external_id="112")
    receipt = await finish._finish(state, outcome="partial", summary="Samples still in progress.")
    assert receipt["revision"] == 1
    reads = 0
    snapshot = completion_admission._effect_snapshot
    def read_effects(state):
        nonlocal reads
        reads += 1
        if reads == unavailable_on_read:
            raise OSError("original owner state is temporarily unavailable")
        return snapshot(state)
    monkeypatch.setattr(completion_admission, "_effect_snapshot", read_effects)
    observed = []
    async def job_status(state, *, scheduler, job_id, submission_nonce):
        observed.append((scheduler, job_id, submission_nonce))
        led.append("job_terminal", nonce=submission_nonce, derived_state="COMPLETED", exit_code=0)
    monkeypatch.setattr(resource_manager, "_job_status", job_status)
    candidate = LoopResult("Samples still in progress.", 1, messages=[], terminal_cause="model_finished")
    async def runner():
        pytest.fail("The acknowledged report must not start another model turn.")
    result = await asyncio.wait_for(completion_driver.drive(load_harness("experiment"), state, [], object(),
                                                           runner, candidate=candidate), 8)
    assert result.completion_admission["disposition"] == "allow"
    assert observed == [("slurm", "112", "original")]
    assert len([r for r in led.records() if r["kind"] == "finish"]) == 1


@pytest.mark.parametrize("sibling", [False, True])
def test_only_enforced_output_roots_can_exclude_a_pending_shell_writer(tmp_path, sibling):
    from nodes.experiment.tests.test_v3_finish_reports_child_obligation_effect import _operation_run
    from nodes.experiment.tools import action_boundary, safe_bash

    state, output = _operation_run(tmp_path)
    asyncio.run(safe_bash._safe_write_file(state, path=str(output), content="real sample"))
    root = output.parent.with_name("other") if sibling else output.parent
    handle = action_boundary.begin(state, tool="safe_run_bash", command="pending diagnostic",
                                   work_root=str(root), enforced_write_roots=[root])
    request = dict(outcome="success", summary="Built the specified file.", deliverables=[{"path": str(output)}])
    result = asyncio.run(finish._finish(state, **request))
    assert result["outcome"] == ("success" if sibling else "partial"), result
    assert any(c.get("action") == handle.action_id for c in result["contradictions"]) != sibling
    assert admission(state).disposition == "suspend"
    action_boundary.settle(state, handle, outcome="settled", exit_code=0)
    assert admission(state).disposition == "allow"


def test_missing_finish_response_recovers_its_exact_dispatch_after_later_job_activity(tmp_path):
    from core import approvals
    from core.tool_registry import execute, get_tool

    state = _state(tmp_path)
    args = {"outcome": "partial", "summary": "Initial measurement."}
    state._tool_dispatches = {"submitted": "original-dispatch"}
    with approvals.invocation(state, "finish", args, call_id="submitted"):
        receipt = asyncio.run(execute("finish", state, **args))
    assert receipt["status"] == "success"
    led = ledger.open_ledger(state, write=True)
    led.append("intent", nonce="later", scheduler="slurm")
    with approvals.invocation(state, "finish", args, call_id="submitted"):
        replayed = asyncio.run(execute("finish", state, **args))
    assert receipt["closure_id"] == replayed["closure_id"]
    recover = get_tool("finish").interrupted_recovery
    assert recover(args, state=state, tool_call_id="submitted")["result"]["delivery_digest"] == receipt["delivery_digest"]
    assert recover({**args, "summary": "different"}, state=state, tool_call_id="submitted") is None
    assert len([r for r in led.records() if r["kind"] == "finish"]) == 1
    assert admission(state).disposition == "suspend"
    later = {**args, "summary": "Materially revised result."}
    with approvals.invocation(state, "finish", later, call_id="revised"):
        revised = asyncio.run(execute("finish", state, **later))
    assert revised["revision"] == 2
    historical = recover(args, state=state, tool_call_id="submitted")["result"]
    assert historical["closure_id"] == receipt["closure_id"]
    from core.task_outcome import task_outcome
    assert task_outcome(state)["detail"] == later["summary"]


def test_native_exit_outlives_missing_node_bookkeeping_without_inventing_a_producer(tmp_path, monkeypatch):
    import shlex
    import sys
    from core import approvals
    from nodes.experiment.tests.test_v3_finish_reports_child_obligation_effect import _operation_run
    from nodes.experiment.tools import action_boundary, safe_bash

    state, output = _operation_run(tmp_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    args = {"cmd": shlex.quote(sys.executable) + " -c " + shlex.quote("print('sample ready')"),
            "cwd": str(output.parent)}
    with monkeypatch.context() as patch:
        patch.setattr(action_boundary, "settle", lambda *a, **k: {"status": "effect_recording_uncertain"})
        with approvals.invocation(state, "safe_run_bash", args, call_id="original"):
            result = asyncio.run(safe_bash._safe_run_bash(state, **args))
    assert result["status"] == "effect_recording_uncertain"
    assert admission(state).disposition == "allow"
    events = ledger.open_ledger(state).records()
    settled = [row for row in events if row.get("observation_source") == "process_tree_settlement"]
    assert len(settled) == 1 and settled[0]["exit_code"] == 0
    assert settled[0]["action_id"] == settled[0]["original_dispatch"]["action_id"]
    assert not any(r["kind"] == "observation" and r["action_id"] == settled[0]["action_id"] for r in events)


@pytest.mark.parametrize("tool, field", [("safe_run_bash", "cmd"), ("safe_execute_python", "code")])
def test_a_returned_command_with_lost_ack_recovers_its_native_exit_only_once(tmp_path, tool, field):
    import shlex
    import sys
    from core import approvals
    from core.tool_registry import get_tool
    from nodes.experiment.tests.test_v3_finish_reports_child_obligation_effect import _operation_run
    from nodes.experiment.tools import safe_bash

    state, output = _operation_run(tmp_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    code = "with open('only_once.txt', 'a') as f: f.write('x')"
    command = shlex.join([sys.executable, "-c", code]) if field == "cmd" else code
    args = {field: command, "cwd": str(output.parent)}
    state._tool_dispatches = {"native-exit": "original-checkpoint"}
    with approvals.invocation(state, tool, args, call_id="native-exit"):
        result = asyncio.run(getattr(safe_bash, "_" + tool)(state, **args))
    assert result["status"] == "success", result
    recovery = get_tool(tool).interrupted_recovery
    assert callable(recovery)
    for _ in range(2):
        restored = recovery(args, state=state, tool_call_id="native-exit")
        assert restored and restored["result"]["status"] == "process_exited"
        assert restored["result"]["returncode"] == 0
        assert restored["result"]["observation_source"] == "process_tree_settlement"
    assert (output.parent / "only_once.txt").read_text() == "x"
    other = "safe_run_bash" if field == "code" else "safe_execute_python"
    assert get_tool(other).interrupted_recovery(args, state=state, tool_call_id="native-exit") is None
    assert recovery({**args, field: command+" "}, state=state, tool_call_id="native-exit") is None
