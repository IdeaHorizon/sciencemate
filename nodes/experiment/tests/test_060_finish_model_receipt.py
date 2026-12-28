"""The model sees a committed receipt, while the frozen delivery keeps full evidence."""

from __future__ import annotations

import asyncio
import json

import pytest

from core.state import State
from core.tool_registry import execute as execute_tool
from nodes.experiment.tools import delivery_transaction, finish, ledger, run_bootstrap


def _state(tmp_path):
    state = State.new(
        node_type="experiment", base_dir=tmp_path / "runs",
        project_id="finish-receipt", session_id="owner",
    )
    state.hook_state["node_inputs"] = {
        "experiment_spec": "Run a local self-test and report its result.",
        "prereg_assignment": {"kind": "none", "reason": "fixture"},
        "scope": "operation",
        "operation_category": "environment_probe",
    }
    asyncio.run(run_bootstrap.establish(state))
    led = ledger.open_ledger(state, write=True)
    led.append(
        "action_started", action_id="self-test", tool="safe_run_bash",
        effect_class="experiment", command="true", work_root="run",
    )
    led.append("action_settled", action_id="self-test", state="settled", exit_code=0)
    return state


def test_registered_finish_returns_small_receipt_and_keeps_full_delivery(tmp_path):
    state = _state(tmp_path)
    kwargs = {"outcome": "partial", "summary": "Self-test ran; remaining work is disclosed."}

    receipt = asyncio.run(execute_tool("finish", state, **kwargs))

    assert receipt["status"] == "success", receipt
    assert receipt["outcome"] == "partial"
    assert receipt["revision"] == 1
    assert receipt["reused_manifest"] is False
    assert "delivery" not in receipt and "gaps" not in receipt
    assert "结束" in receipt["next_action"]
    assert len(json.dumps(receipt, ensure_ascii=False)) < 2_000
    assert set(receipt["artifact_ids"]) == set(delivery_transaction.TRIO)
    for artifact_id in receipt["artifact_ids"].values():
        assert state.artifact_head(artifact_id).frozen is True

    replay = asyncio.run(execute_tool("finish", state, **kwargs))
    assert replay["status"] == "success" and replay["reused_manifest"] is True
    assert replay["closure_id"] == receipt["closure_id"]
    assert replay["revision"] == 1
    assert "required_satisfied" not in replay
    full = asyncio.run(finish._finish(state, **kwargs))
    assert full["delivery"]["outcome"] == "partial"
    assert full["artifact_ids"] == receipt["artifact_ids"]


def test_large_evidence_does_not_hide_terminal_signal_or_rewrite_refusals():
    huge = {
        "status": "success", "closure_id": "closure", "revision": 2,
        "reused_manifest": False, "artifact_ids": {kind: kind for kind in delivery_transaction.TRIO},
        "delivery": {
            "outcome": "failed", "gaps": [{"evidence": "x" * 400_000}],
            "contradictions": [], "limitations": ["real failure"],
        },
    }
    receipt = finish._model_finish_receipt(huge)
    assert receipt["outcome"] == "failed" and receipt["gap_count"] == 1
    assert len(json.dumps(receipt, ensure_ascii=False)) < 2_000

    refusal = {"status": "success_unsupported", "gaps": [{"gap": "missing"}]}
    assert finish._model_finish_receipt(refusal) is refusal


def test_registered_receipt_uses_sealed_claim_not_recovery_call_arguments(
    tmp_path, monkeypatch,
):
    state = State.new(
        node_type="experiment", base_dir=tmp_path / "runs",
        project_id="finish-recovery", session_id="owner",
    )

    async def recovered(_state, outcome, summary, **_kwargs):
        assert outcome == "success" and summary == "new request"
        return {
            "status": "success", "closure_id": "old-closure",
            "revision": 1, "reused_manifest": True,
            "artifact_ids": {kind: kind for kind in delivery_transaction.TRIO},
            "delivery": {
                "outcome": "blocked", "summary": "sealed older claim",
                "gaps": [{"gap": "missing input"}], "contradictions": [],
                "limitations": ["input was unavailable"],
                "next_step": "request the input",
                "blocker": {"summary": "data handoff pending"},
            },
        }

    monkeypatch.setattr(finish, "_finish", recovered)
    # The full suite may re-register tools from a reloaded module. Exercise the
    # wrapper owned by this module for this mocked recovery branch; the first
    # test above separately verifies the actual registered dispatch path.
    receipt = asyncio.run(finish._finish_for_model(
        state, outcome="success", summary="new request",
    ))
    assert receipt["status"] == "success"
    assert receipt["outcome"] == "blocked"
    assert receipt["sealed_summary"] == "sealed older claim"
    assert receipt["sealed_limitations"] == ["input was unavailable"]
    assert receipt["sealed_next_step"] == "request the input"
    assert receipt["sealed_blocker_summary"] == "data handoff pending"
    assert receipt["revision"] == 1 and receipt["reused_manifest"] is True

def test_last_acknowledged_finish_returns_the_sealed_report_and_respects_new_work(tmp_path):
    from types import SimpleNamespace
    from core.llm import LLMMessage
    from nodes.experiment.completion_admission import return_sealed_finish

    state = _state(tmp_path)
    summary = "Actual partial result. " * 40
    receipt = asyncio.run(execute_tool("finish", state, outcome="partial", summary=summary,
                                       limitations=["sample missing"]))
    call = {"id": "done", "type": "function",
            "function": {"name": "finish", "arguments": "{}"}}
    request = LLMMessage(role="assistant", tool_calls=[call])
    result = LLMMessage(role="tool", name="finish", tool_call_id="done", content=json.dumps(receipt))
    ctx = SimpleNamespace(state=state, messages=[request, result])
    assert receipt["details_truncated"]
    return_sealed_finish(ctx)
    terminal = state.hook_state.pop("_loop_terminal")
    assert terminal["requested_by"] == "experiment.finish"
    assert summary.strip() in terminal["final_text"]
    assert "partial" in terminal["final_text"] and "sample missing" in terminal["final_text"]
    for item in receipt["artifact_ids"].values():
        assert item in terminal["final_text"]

    from core.llm import framework_notice
    ctx.messages.append(framework_notice("Current workspace status"))
    return_sealed_finish(ctx)
    assert state.hook_state.pop("_loop_terminal")["requested_by"] == "experiment.finish"
    ctx.messages.append(LLMMessage(role="user", content="Compare another sample."))
    return_sealed_finish(ctx)
    assert "_loop_terminal" not in state.hook_state
    ctx.messages.pop()
    for change in ({"revision": 2}, {"status": "error"}, {"delivery_digest": "different"}):
        result.content = json.dumps({**receipt, **change})
        return_sealed_finish(ctx)
        assert "_loop_terminal" not in state.hook_state
    result.content = json.dumps(receipt)
    request.tool_calls = [call, {**call, "id": "later"}]
    return_sealed_finish(ctx)
    assert "_loop_terminal" not in state.hook_state


def test_restored_finish_batch_returns_without_another_model_request(tmp_path):
    from core.agent_loop import run_loop
    from core.llm import LLMMessage
    from core.loader import load_harness
    from nodes.experiment import hooks  # register the production completion provider

    state = _state(tmp_path)
    receipt = asyncio.run(execute_tool("finish", state, outcome="partial", summary="One sample remains."))
    call = {"id": "returned", "type": "function",
            "function": {"name": "finish", "arguments": "{}"}}
    messages = [LLMMessage(role="assistant", tool_calls=[call]),
                LLMMessage(role="tool", tool_call_id="returned", name="finish", content=json.dumps(receipt))]
    harness = load_harness("experiment")
    assert hooks.experiment_completion_admission is not None
    result = asyncio.run(run_loop(harness, state, messages, llm=None))
    assert result.terminal_cause == "hook_terminal_completed"
    assert "One sample remains." in result.final_text


def test_runtime_manifest_is_a_versioned_reference_and_never_a_sampling_result(tmp_path):
    from nodes.experiment.tools import run_contract

    state = _state(tmp_path)
    run_contract.create_run_manifest(state, loop_result={"status": "running"})
    entry = state.list_artifacts("run_manifest", own_only=True)[0]
    path = state.find_artifact_path(entry["id"])
    head = state.artifact_head(entry["id"])
    sources = []
    check = {"path": str(path), "non_empty": True}
    legacy = finish._file_evidence(state, sources, check, allow_input_reference=False)
    assert not legacy["passed"]  # A formal request for an action-produced file still needs one.
    evaluated = finish._file_evidence(state, sources, check, allow_input_reference=True)
    assert evaluated["passed"], evaluated
    evidence = evaluated["evidence"]
    assert evidence["producers"] == [] and evidence["object_kind"] == "runtime_record_reference"
    assert evidence["record_reference"] == {"type": "run_manifest", "run_id": state.run_id,
        "artifact_id": head.artifact_id, "version": head.version, "content_hash": head.sha256}
    copied = path.with_name("run_manifest__copy.json")
    copied.write_bytes(path.read_bytes())
    assert not finish._file_evidence(state, sources, {"path": str(copied)}, allow_input_reference=True)["passed"]
    other = _state(tmp_path / "other")
    assert run_contract.run_manifest_reference(other, path, head.sha256) is None
    path.write_text("{}")
    assert not finish._file_evidence(state, sources, check, allow_input_reference=True)["passed"]


async def _observed_tree_receipt(state, args, argv):
    """A fixed test process outside the managed backend. Never relabel a Job receipt."""
    import os
    from shared.lib import process_control
    from shared.lib.cancellable_subprocess import _settle_tree, group_killer
    from nodes.experiment.tools import action_boundary

    handle = action_boundary.begin(state, tool="safe_run_bash", command=args["cmd"], work_root=args["cwd"])
    marker = process_control.new_launch_marker()
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=args["cwd"], env={**os.environ, process_control.LAUNCH_MARKER: marker},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, **process_control.group_spawn_kwargs())
    # Bind the process group and birth identity while the fixture waits on stdin.
    close_group = group_killer(proc)
    tree = process_control.ProcessTree(proc.pid, marker)
    stdout, _ = await proc.communicate(b"x")
    assert stdout.strip() == b"123" and proc.returncode == 0
    return await _settle_tree(
        state, proc, tree, None, None, close_group,
        backend_name=None, marker=marker, payload_status="done", payload_returncode=proc.returncode,
        owner_action_id=handle.action_id)


@pytest.mark.parametrize("source", ["managed", "observed_tree"])
def test_finished_payload_can_reconcile_its_actual_native_receipt_without_relaunch(tmp_path, monkeypatch, source):
    import shlex
    import shutil
    import sys
    from core import approvals
    from shared.lib import process_control
    from nodes.experiment.tools import safe_bash
    from nodes.experiment.tests.test_v3_finish_reports_child_obligation_effect import _operation_run

    state, target = _operation_run(tmp_path)
    work = target.parent
    work.mkdir(parents=True, exist_ok=True)
    def unavailable(*args, **kwargs):
        raise SystemError("native observer unavailable")
    with monkeypatch.context() as m:
        m.setattr(process_control.ProcessTree, "settle", unavailable)
        m.setattr(process_control, "observe_previous_exit", unavailable)
        code = "print(123)" if source == "managed" else "import sys; sys.stdin.read(1); print(123)"
        argv = [sys.executable, "-c", code]
        args = {"cmd": shlex.join(argv), "cwd": str(work)}
        with approvals.invocation(state, "safe_run_bash", args, call_id="physical-read"):
            if source == "managed":
                first = asyncio.run(safe_bash._safe_run_bash(state, **args))
                assert first["status"] == "unknown", first
                receipt = first["process_tree_receipt"]
            else:
                receipt = asyncio.run(_observed_tree_receipt(state, args, argv))
                assert receipt["scope"]["kind"] == "observed_tree"
    assert receipt["payload_returncode"] == 0 and receipt["cleanup_confirmed"] is False
    scope = receipt["scope"]
    wrong_basis = "kernel_scope" if receipt["basis"] == "observed_tree" else "observed_tree"
    assert process_control.observe_previous_exit({**receipt, "scope": {**scope, "host": {}}}) is False
    assert process_control.observe_previous_exit({**receipt, "basis": wrong_basis}) is False
    if scope["kind"] == "cgroup":
        assert scope["stop_confirmed"] is True
        assert not process_control.observe_previous_exit({**receipt, "scope": {**scope, "stop_confirmed": False}})
    import os
    live = {"pid": os.getpid(), "birth_identity": process_control.birth_identity(os.getpid())}
    assert not process_control.observe_previous_exit({**receipt, "known_processes": [*receipt["known_processes"], live]})
    try:
        result = asyncio.run(finish._finish(state, outcome="partial", summary="Output still needs interpretation."))
        assert result["status"] == "success", result
        from nodes.experiment.completion_admission import _effect_snapshot
        actions = _effect_snapshot(state)["actions"]
        rows = ledger.open_ledger(state).records()
        repaired = [r for r in rows if r.get("observation_source") == "process_tree_reobserved"]
        from core.tool_registry import get_tool
        recover = get_tool("safe_run_bash").interrupted_recovery
        state._tool_dispatches = {"physical-read": receipt["owner"]["dispatch_anchor"]}
        restored = recover(args, state=state, tool_call_id="physical-read")
        if scope["kind"] == "job":
            # A finished payload does not acknowledge termination of the Windows Job.
            from core.completion import CompletionContext
            from nodes.experiment.completion_admission import experiment_completion_admission
            assert scope["backend"] == "win32" and not process_control.observe_previous_exit(receipt)
            assert [a["action_id"] for a in actions] == [receipt["owner"]["action_id"]]
            assert actions[0]["state"] == "started" and not repaired and restored is None
            ctx = CompletionContext(harness=None, state=state, messages=[], turn=1, can_reenter=True)
            decision = experiment_completion_admission(ctx, None)
            assert (decision.disposition, decision.code) == ("suspend", "experiment_live_or_unknown_effect")
        else:
            assert not actions
            assert len(repaired) == 1 and repaired[0]["exit_code"] == 0
            assert restored["result"]["status"] == "process_exited" and restored["result"]["returncode"] == 0
        assert recover({**args, "cmd": "different"}, state=state, tool_call_id="physical-read") is None
        state._tool_dispatches["physical-read"] = "another invocation"
        assert recover(args, state=state, tool_call_id="physical-read") is None
        assert asyncio.run(finish._finish(state, outcome="partial", summary="Output still needs interpretation."))["status"] == "success"
        rows = ledger.open_ledger(state).records()
        assert len([r for r in rows if r.get("kind") == "action_started" and r["tool"] == "safe_run_bash"]) == 1
        assert [r for r in rows if r.get("observation_source") == "process_tree_reobserved"] == repaired
    finally:
        if receipt.get("retained_scratch_path"):
            shutil.rmtree(receipt["retained_scratch_path"], ignore_errors=True)
