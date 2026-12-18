"""Offline end-to-end replay of the formal study path with real on-disk ledgers."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json

import pytest

from core import obligations, study_feedback
from core.formal_study import dispatch_inputs, formal_binding
from core.planned_task_proposal import ProposalPending
from core.research_intake import record_human_input
from core.state import State
from core.tool_registry import execute
from nodes.analysis.assessment_window import returned_study_context
from nodes.experiment.tools import execution_context, job_settlement, ledger, run_bootstrap
from nodes.experiment.tools import study_measurement as measure
from nodes.experiment.tools.preflight import formal_launch_block
from nodes.writing.tools.w_deliver import review_evidence_manifest
from shared.lib.study_comparison import record_return
from tests.test_formal_study import CONTRACT, declare, install_contract, sources
from tests.test_planned_task_proposals import accept, project, publish, rows  # noqa: F401


def _arm(n, size=400):
    return {"stage": CONTRACT["measurement_stage"], "data_version": CONTRACT["data_version"],
            "predictions": {str(i): ("yes" if i < n else "no") for i in range(size)}}


def _contract(kind="drop_max", threshold=0.2):
    return {**CONTRACT, "verification": {"kind": "exact_accuracy/v1", "rule": kind,
            "threshold": threshold, "arms": ["reference", "treatment"],
            "labels": "experiments/labels.json", "predictions": "experiments/out/result-{attempt}.json"}}


def test_macro_gap_and_metric_change_do_not_validate_an_unmatched_final_comparison():
    policy = _contract("absolute_gap_max", 0.03)
    labels = {str(i): "yes" for i in range(800)}
    values = {"reference": _arm(665, 800), "treatment": _arm(440, 800)}
    observed = measure.recompute(policy, labels, values)
    assert observed["conformance"] == "failed" and observed["value"] == 0.28125
    values["treatment"] = _arm(641, 800)
    assert measure.recompute(policy, labels, values)["conformance"] == "passed"  # exact boundary
    values["treatment"]["stage"] = "before pruning"
    with pytest.raises(ValueError, match="stage"):
        measure.recompute(policy, labels, values)
    values["treatment"] = _arm(665, 799)
    with pytest.raises(ValueError, match="denominator"):
        measure.recompute(policy, labels, values)
    values["treatment"] = _arm(0, 800)
    values["treatment"]["predictions"].update({str(i): "prefix yes" for i in range(796)})
    assert measure.recompute(policy, labels, values)["counts"]["treatment"]["numerator"] == 0
    with pytest.raises(ValueError, match="Duplicate"):
        json.loads('{"a":"x","a":"y"}', object_pairs_hook=measure._unique)


def _run(parent, node, session=None):
    return State.new(node, parent.root.parent, project_id=parent.project_id, project_worktree=parent.project_worktree,
                     session_id=parent.session_id if session is None else session)


COMMAND = "python3 evaluate.py"


async def _study(project, *, dispatch="d-1", start=True):
    parent, analysis = project
    parent.session_id = analysis.session_id = "same-session"
    root = parent.project_worktree
    base = root / "experiments"
    base.mkdir(exist_ok=True)
    (base / "out").mkdir(exist_ok=True)
    (base / "evaluate.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "y=json.loads(Path('labels.json').read_text())\n"
        "arm={'predictions':y,'stage':'after both operations','data_version':'held-out-v1'}\n"
        "try: Path('labels.json').write_text('changed')\n"
        "except PermissionError: pass\n"
        "else: raise AssertionError('protected input was writable')\n"
        "Path('out/result-0.json').write_text(json.dumps({'reference':arm,'treatment':arm}))\n")
    (base / "labels.json").write_text(json.dumps({str(i): "yes" for i in range(400)}))
    contract = _contract()
    contract["implementation"] = {
        "command_sha256": sha256(COMMAND.encode()).hexdigest(), "workdir": "experiments",
        "files": {f"experiments/{name}": measure._hash(base / name) for name in ("evaluate.py", "labels.json")}}
    aid, plan = sources(analysis)
    planned = []
    for key in ("gate", "matrix", "independent"):
        result = await declare(analysis, aid, test_id=key, execution_contract=contract)
        assert result["status"] == "success", result
        planned.append({**rows()[0], "key": key, "test_id": key,
                        "depends_on": ["gate"] if key == "matrix" else []})
    published = await publish(analysis, (aid, plan), tasks=planned)
    assert published["status"] == "success", published
    tasks = {row["key"]: await accept(parent, published["reference"], row["key"]) for row in planned}
    for receipt in tasks.values():
        assert receipt["status"] == "success", receipt
    child = install_contract(_run(parent, "experiment"), tasks["gate"])
    child.parent_dispatch_id = dispatch
    child.parent_run_id = parent.run_id
    child.hook_state["node_inputs"] = dispatch_inputs(parent, tasks["gate"], {}, {})
    if start:
        study_feedback.reserve_dispatch(parent, tasks["gate"], dispatch)
        await run_bootstrap.establish(child)
        assert ledger.bootstrap_phase(child) == "ready"
    return parent, child, tasks


def _launch(child, **kwargs):
    return formal_launch_block(child, {"scientific_params": CONTRACT["scientific_params"]},
                               runner="submit_job", command=kwargs.get("command", COMMAND),
                               workdir=str(child.project_worktree / "experiments"))


def _observe(child, index, n):
    """Only the scheduler is scripted. Production intent, file snapshots, settlement and replay."""
    base = child.project_worktree / "experiments"
    assert not _launch(child), _launch(child)
    owner = ledger.open_ledger(child, write=True)
    nonce = str(index)
    captured = execution_context.capture(child, execution_params={"scientific_params": CONTRACT["scientific_params"]})
    owner.append("intent", nonce=nonce, scheduler="local", output_root=str(base), output_roots=[str(base)],
                 execution_context=captured, **measure.intent(child, COMMAND, str(base)))
    assert _launch(child)["error_code"] == "study_job_unsettled"
    owner.append("submission_attempted", nonce=nonce, scheduler="local",
                 output_baseline=job_settlement.capture_submission_outputs(child, nonce))
    owner.append("job_bound", nonce=nonce, scheduler="local", external_id=f"job-{nonce}")
    (base / "out" / f"result-{index}.json").write_text(json.dumps({"reference": _arm(400), "treatment": _arm(n)}))
    job = dict(scheduler="local", job_id=f"job-{nonce}", submission_nonce=nonce, command=COMMAND, workdir=str(base))
    result = job_settlement.settle_terminal(child, job, evidence={"exit_code": 0})
    assert result["settled"], result
    assert job_settlement.settle_terminal(child, job, evidence={"exit_code": 0})["already"]
    seen = result["record"]["study_measurement"]
    assert seen["conformance"] in ("passed", "failed"), seen
    return seen


def _return(parent, child, artifacts=None, status="completed"):
    return record_return(parent, "experiment", child.hook_state["node_inputs"],
                         {"run_id": child.run_id, "status": status, "artifacts": artifacts or []},
                         child.parent_dispatch_id, {"clean_results", "raw_results"})


async def _decide(analysis, action):
    return await execute("report_scientific_assessment", analysis,
                         assessment="Retain the measured outcome within the original comparison only.",
                         disposition="retain" if action == "continue" else "revise", basis="supplemented_evidence",
                         study_dispatch_id="d-1", study_action=action)


@pytest.mark.asyncio
async def test_exhaustion_survives_restart_and_only_holds_its_dependents(project):
    parent, child, tasks = await _study(project)
    assert _launch(child, command="python3 replacement.py")["error_code"] == "study_implementation_unverified"
    for i, hits in enumerate((0, 2, 0)):
        assert _observe(child, i, hits)["conformance"] == "failed"
    assert _launch(child)["error_code"] == "study_remedies_exhausted"
    receipt = _return(parent, child)
    assert receipt["conformance"] == "failed" and receipt["exhausted"], receipt
    assert [r["value"] for r in receipt["observations"]] == [1, 0.995, 1]
    assert receipt == _return(parent, child)
    assert len([o for o in obligations.collect(parent) if o.kind == "study_return"]) == 1
    analyst = _run(parent, "analysis")
    assert "d-1" in returned_study_context(analyst)[0].content
    assert not returned_study_context(analyst)
    for action in ("continue", "retry"):
        assert (await _decide(analyst, action))["status"] == "error"
    assert (await _decide(_run(parent, "analysis", "different"), "stop"))["status"] == "error"
    assert (await _decide(analyst, "exploratory"))["status"] == "success"
    assert (await _decide(analyst, "exploratory"))["reused"]
    assert not any(o.kind == "study_return" for o in obligations.collect(parent))
    assert (await _decide(_run(parent, "analysis"), "revise"))["status"] == "error"
    recovered = _run(parent, "_orchestrator")
    with pytest.raises(ProposalPending, match="prerequisite"):
        dispatch_inputs(recovered, tasks["matrix"], {}, {})
    assert dispatch_inputs(recovered, tasks["independent"], {}, {})["test_id"] == "independent"
    assert dispatch_inputs(recovered, None, {"task": "diagnose"}, {}) == {"task": "diagnose"}
    assert list(study_feedback.study_status(recovered))[0]["action"] == "exploratory"


@pytest.mark.asyncio
async def test_verified_null_effect_and_new_analysis_release_exact_dependency(project):
    parent, child, tasks = await _study(project)
    assert _observe(child, 0, 400)["value"] == 0
    assert _launch(child)["error_code"] == "study_branch_closed"
    receipt = _return(parent, child)
    assert receipt["conformance"] == "passed", receipt
    with pytest.raises(ProposalPending):
        dispatch_inputs(parent, tasks["matrix"], {}, {})
    author = _run(parent, "writing")
    before = review_evidence_manifest(author)
    decided = await _decide(_run(parent, "analysis"), "continue")
    assert decided["status"] == "success", decided
    assert dispatch_inputs(parent, tasks["matrix"], {}, {})["test_id"] == "matrix"
    after = review_evidence_manifest(author, baseline=before)
    assert after["revision"] != before["revision"]
    assert after["study_comparisons"][0]["assessment"]["artifact_id"] == decided["id"]
    assert review_evidence_manifest(author, baseline=after)["revision"] == after["revision"]


@pytest.mark.asyncio
async def test_dispatch_race_and_user_scope_recheck(project):
    parent, child, tasks = await _study(project, start=False)
    def try_one(key):
        try:
            study_feedback.reserve_dispatch(parent, tasks["gate"], key)
            return key
        except ProposalPending as exc:
            assert exc.code == "study_already_dispatched"
    with ThreadPoolExecutor(2) as workers:
        wins = [v for v in workers.map(try_one, ("left", "right")) if v]
    assert len(wins) == 1
    study_feedback.reserve_dispatch(parent, tasks["gate"], wins[0])
    record_human_input(parent, "现在进度怎么样了？")
    assert formal_binding(child)
    record_human_input(parent, "Do not start any additional training. Use a held-out test.")
    with pytest.raises(ProposalPending, match="scope changed"):
        formal_binding(child)
    assert formal_binding(child, historical=True)
    assert not _launch(child)["job_submitted"]


@pytest.mark.asyncio
async def test_output_reuse_source_mutation_and_unknown_jobs_are_not_passes(project):
    parent, child, tasks = await _study(project)
    base = parent.project_worktree / "experiments"
    (base / "out" / "result-0.json").write_text("stale")
    assert "already exists" in _launch(child)["error"]
    (base / "evaluate.py").write_text("replacement")
    assert "changed" in _launch(child)["error"]
    owner = ledger.open_ledger(child, write=True)
    owner.append("intent", nonce="uncertain", scheduler="local")
    receipt = _return(parent, child)
    assert receipt["conformance"] == "missing" and receipt["unsettled"]
    assert (await _decide(_run(parent, "analysis"), "continue"))["status"] == "error"



@pytest.mark.asyncio
async def test_real_local_job_and_verified_sibling_return(project, monkeypatch):
    from shared.tools import run_node
    from nodes.experiment.tools import resource_manager
    parent, _, tasks = await _study(project, start=False)
    parent.hook_state["_callable_nodes"] = ["experiment", "analysis"]
    observed = []

    async def run_experiment(host, node, arguments):
        child = install_contract(_run(host, node), tasks["gate"])
        child.parent_dispatch_id = arguments["parent_dispatch_id"]
        child.parent_run_id = host.run_id
        child.hook_state["node_inputs"] = arguments["node_inputs"]
        assert child.hook_state["node_inputs"]["test_id"] == "gate"
        await run_bootstrap.establish(child)
        base = child.project_worktree / "experiments"
        result = await resource_manager._submit_job(
            child, command=COMMAND, scheduler="local", workdir=str(base), output_paths=[str(base)],
            foreground_wait_s=20, walltime_minutes=1, dry_run=False,
            execution_params={"scientific_params": CONTRACT["scientific_params"]})
        assert result.get("job_id"), result
        rows = ledger.open_ledger(child).records()
        observed.extend(r for r in rows if r.get("kind") == "job_terminal")
        assert observed, (result, [r["kind"] for r in rows])
        return {"status": "completed", "run_id": child.run_id, "state_dir": str(child.root), "artifacts": []}

    monkeypatch.setattr(run_node, "_execute_with_infra_retry", run_experiment)
    identity = {k: tasks["gate"][k] for k in ("task_instance_uuid", "task_contract_digest")}
    result = await run_node._run_node_tool(parent, "experiment", **identity)
    assert result.get("study_comparison_result"), result
    returned = result["study_comparison_result"]
    assert returned["conformance"] == "passed", (returned, observed)
    assert len(observed) == 1
    assert returned["analysis_run_id"] is None
    analyst = _run(parent, "analysis")
    decision = await execute("report_scientific_assessment", analyst, assessment="The measured effect is zero.",
                             disposition="retain", basis="supplemented_evidence", study_action="continue",
                             study_dispatch_id=returned["dispatch_id"])
    assert decision["status"] == "success", decision
    assert dispatch_inputs(parent, tasks["matrix"], {}, {})["test_id"] == "matrix"



def test_full_review_is_bound_to_actual_evidence_even_when_paper_bytes_stay_fixed(tmp_path, monkeypatch):
    from core.science_evidence import collect_science_evidence
    from nodes.writing.tests.test_project_native_review import _bound_author
    from tests.test_science_evidence import _write
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "review-home"))
    author = _bound_author(tmp_path)
    author.session_id = "same-session"
    parent = _run(author, "_orchestrator")
    producer = _run(parent, "analysis")
    parent, child, tasks = asyncio.run(_study((parent, producer)))
    verified = _observe(child, 0, 400)
    _return(parent, child)
    assert asyncio.run(_decide(_run(parent, "analysis"), "continue"))["status"] == "success"
    aid, _ = _write(author, monkeypatch)
    before = collect_science_evidence(parent, manuscript_id=aid)
    assert before["ready"], before["gaps"]
    assert before["study_comparisons"][0]["evidence_use"] == "verified_measurement"
    (ledger.ledger_dir(child) / "measurements" / verified["predictions_sha256"]).write_bytes(b"changed")
    after = collect_science_evidence(parent, manuscript_id=aid)
    assert not after["ready"] and any("独审" in gap for gap in after["gaps"])
    assert after["study_comparisons"][0]["evidence_use"] == "diagnostic"
    with pytest.raises(ProposalPending):
        dispatch_inputs(parent, tasks["matrix"], {}, {})
    assert next(study_feedback.study_status(parent))["owed_by"] == "analysis"
    analyst = _run(parent, "analysis")
    assert asyncio.run(_decide(analyst, "continue"))["status"] == "error"
    assert asyncio.run(_decide(analyst, "revise"))["status"] == "success"
    row = next(study_feedback.study_status(parent))
    assert row["owed_by"] is None and row["action"] == "revise"
    assert row["decision_history"][0]["assessment"] == before["study_comparisons"][0]["assessment"]


@pytest.mark.asyncio
async def test_cannot_reset_attempt_by_changing_child_or_replaying_a_return(project, monkeypatch):
    from shared.tools.run_node import _run_child_dispatch
    parent, child, tasks = await _study(project)
    _observe(child, 0, 0)
    replacement = install_contract(_run(parent, "experiment"), tasks["gate"])
    replacement.parent_dispatch_id = child.parent_dispatch_id
    with pytest.raises(ProposalPending, match="original study job"):
        study_feedback.bind_attempt(replacement, formal_binding(replacement))
    receipt = _return(parent, child)
    async def must_not_start(*args, **kwargs):
        pytest.fail("replayed a completed physical dispatch")
    monkeypatch.setattr("shared.tools.run_node._execute_with_infra_retry", must_not_start)
    restored = await _run_child_dispatch(parent, "experiment", child.hook_state["node_inputs"],
                                         None, None, tasks["gate"], None, child.parent_dispatch_id)
    assert restored["recovered"] and restored["study_comparison_result"] == receipt
    assert not (await _decide(_run(parent, "analysis"), "retry"))["status"] == "success"



@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["analysis", "_orchestrator"])
async def test_native_job_loop_with_scripted_provider_only(project, monkeypatch, caller):
    """The provider is offline. Dispatch, bootstrap, execution, delivery and judgment are real."""
    await _native_job_and_decision(project, monkeypatch, caller)


async def _native_job_and_decision(project, monkeypatch, caller):
    from core.llm import LLMClient
    from nodes.writing.tests.test_complete_work_owner_loop import response
    host, _, tasks = await _study(project, start=False)
    parent = host if caller == "_orchestrator" else _run(host, "analysis")
    parent.hook_state["_callable_nodes"] = ["experiment"]
    base = host.project_worktree / "experiments"
    before = {name: measure._hash(base / name) for name in ("labels.json", "evaluate.py")}
    target = base / "out" / "result-0.json"
    replies = []

    async def provider(_client, messages, **kwargs):
        calls = [m for m in messages if getattr(m, "role", "") == "tool"]
        if not replies:
            replies.append("submit")
            return response("submit_job", dict(command=COMMAND, scheduler="local", workdir=str(base),
                            output_paths=[str(base)], foreground_wait_s=20, walltime_minutes=1, dry_run=False,
                            execution_params={"scientific_params": CONTRACT["scientific_params"]}), call_id="start")
        if len(replies) == 1:
            replies.append(calls[-1].content if calls else "no receipt")
            return response("finish", dict(outcome="success", summary="Saved the matched comparison.",
                            deliverables=[{"path": str(target), "obligation_id": "pairs"}]), call_id="return")
        raise AssertionError(str(calls[-1].content)[:1200])

    monkeypatch.setattr(LLMClient, "chat", provider)
    identity = {k: tasks["gate"][k] for k in ("task_instance_uuid", "task_contract_digest")}
    result = await execute("run_node", parent, node_type="experiment",
                           node_inputs={"required_outputs": [{"id": "pairs", "kind": "file", "path": str(target)}]},
                           **identity)
    receipt = result.get("study_comparison_result") or {}
    assert {name: measure._hash(base / name) for name in before} == before
    assert target.is_file()
    assert receipt.get("conformance") == "passed", (result, replies)
    analyst = parent if caller == "analysis" else _run(host, "analysis")
    decision = await execute("report_scientific_assessment", analyst, assessment="Zero difference on the holdout.",
                             disposition="retain", basis="supplemented_evidence", study_action="continue",
                             study_dispatch_id=receipt["dispatch_id"])
    assert decision["status"] == "success", decision
    assert dispatch_inputs(host, tasks["matrix"], {}, {})["test_id"] == "matrix"
    return receipt, decision


@pytest.mark.asyncio
async def test_superseding_a_prerequisite_only_blocks_its_dependents(project):
    parent, child, tasks = await _study(project)
    _observe(child, 0, 400)
    _return(parent, child)
    assert (await _decide(_run(parent, "analysis"), "continue"))["status"] == "success"
    assert dispatch_inputs(parent, tasks["matrix"], {}, {})["test_id"] == "matrix"
    gate = tasks["gate"]
    revision = await execute("task", parent, action="contract", task_id=gate["task_instance_uuid"],
                             parent_revision_digest=gate["task_contract_digest"],
                             no_prereg_reason="diagnostic", target_node="experiment")
    assert revision["status"] == "success", revision
    with pytest.raises(ProposalPending, match="prerequisite"):
        dispatch_inputs(parent, tasks["matrix"], {}, {})
    assert dispatch_inputs(parent, tasks["independent"], {}, {})["test_id"] == "independent"
    assert next(study_feedback.study_status(parent))["action"] == "continue"


@pytest.mark.asyncio
async def test_racing_decisions_never_publish_the_losing_report(project):
    parent, child, _ = await _study(project)
    _observe(child, 0, 400)
    _return(parent, child)
    authors = [_run(parent, "analysis") for _ in range(2)]
    actions = ["continue", "stop"]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda i: asyncio.run(_decide(authors[i], actions[i])), [0, 1]))
    assert sorted(result["status"] for result in results) == ["error", "success"], results
    winner = next(i for i, result in enumerate(results) if result["status"] == "success")
    assert not parent.read_artifact("analysis_report__scientific_assessment_" + authors[1-winner].run_id)
    assert (await _decide(authors[winner], actions[winner]))["reused"]
    assert (await _decide(authors[winner], actions[1-winner]))["status"] == "error"
    assert parent.read_artifact(results[winner]["id"])["version"] == results[winner]["version"]
    assert next(study_feedback.study_status(parent))["action"] == actions[winner]



@pytest.mark.parametrize("caller,visual_fixture", [("analysis", False), ("_orchestrator", True)])
def test_local_process_through_manuscript_review(tmp_path, monkeypatch, caller, visual_fixture):
    """Keep one project and dispatch from the real subprocess through native review.

    A scripted reviewer cannot certify PDF inspection. A separate review fixture
    supplies explicit inspection receipts to exercise the positive closeout path.
    """
    from core.science_evidence import collect_science_evidence
    from nodes.writing.tests.test_author_delivery import _rendered, _native_reviewer
    from nodes.writing.tests.test_project_native_review import _bound_author, _NativeReviewerScript
    from nodes.writing.tools import w_deliver, w_referee
    from nodes.writing.tools.w_common import manuscript_dir
    monkeypatch.setenv("HARNESS_FRAMEWORK_HOME", str(tmp_path / "joint-home"))
    author = _bound_author(tmp_path)
    author.session_id = "same-session"
    parent = _run(author, "_orchestrator")
    project = parent, _run(parent, "analysis")
    with monkeypatch.context() as job_provider:
        receipt, decision = asyncio.run(_native_job_and_decision(project, job_provider, caller))
    observed = receipt["observations"][0]
    table = author.project_worktree / "paper" / "analysis" / "results.csv"
    table.parent.mkdir(parents=True, exist_ok=True)
    table.write_text(f"condition,difference\ntreatment,{observed['value']}\n")
    section = manuscript_dir(author) / "sections" / "results.tex"
    section.write_text(section.read_text() + f"\nMeasured accuracy difference was {observed['value']}.\n")
    _rendered(author)
    if visual_fixture:
        _native_reviewer(author, monkeypatch)
    else:
        script = _NativeReviewerScript(author)
        monkeypatch.setattr("core.llm.LLMClient", lambda *args, **kwargs: script)
    decision_report = asyncio.run(w_referee._referee_review(author))
    assert decision_report["status"] == "success", decision_report
    if not visual_fixture:
        assert "Measured accuracy difference was" in script.source
    submitted = asyncio.run(w_deliver._submit_manuscript(author))
    assert submitted["status"] == "success", submitted
    if not visual_fixture:
        assert any("unverified" in gap for gap in submitted["known_gaps"])
    facts = collect_science_evidence(parent, manuscript_id=submitted["artifact"]["id"])
    result, = facts["study_comparisons"]
    assert result["assessment"]["artifact_id"] == decision["id"]
    assert result["dispatch_id"] == receipt["dispatch_id"]
    assert result["observations"][0]["predictions_sha256"] == observed["predictions_sha256"]
    assert result["evidence_use"] == "verified_measurement"
    if visual_fixture:
        assert facts["ready"], facts["gaps"]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True])
async def test_failed_attempt_keeps_input_integrity_evidence_across_recovery(
    project, missing,  # noqa: F811
):
    parent, child, _ = await _study(project)
    base = child.project_worktree / "experiments"
    source = base / "labels.json"
    original = measure._hash(source)
    owner = ledger.open_ledger(child, write=True)
    context = execution_context.capture(
        child, execution_params={"scientific_params": CONTRACT["scientific_params"]})
    owner.append("intent", nonce="broken", scheduler="local", output_root=str(base),
                 output_roots=[str(base)], execution_context=context,
                 **measure.intent(child, COMMAND, str(base)))
    owner.append("submission_attempted", nonce="broken", scheduler="local",
                 output_baseline=job_settlement.capture_submission_outputs(child, "broken"))
    owner.append("job_bound", nonce="broken", scheduler="local", external_id="j")
    if missing:
        source.unlink()
    else:
        source.write_text("changed")
    job = dict(scheduler="local", job_id="j", submission_nonce="broken",
               command=COMMAND, workdir=str(base))
    settled = job_settlement.settle_terminal(child, job, evidence={"exit_code": 1})
    assert settled["settled"]
    seen = settled["record"]["study_measurement"]
    assert seen["input_integrity"] == {
        "path": "experiments/labels.json", "expected_sha256": original,
        "actual_sha256": None if missing else measure._hash(source),
        "status": "unverifiable" if missing else "changed",
    }
    receipt = _return(parent, child, status="failed")
    assert receipt["conformance"] == "missing" and receipt["evidence_use"] == "diagnostic"
    assert receipt["input_integrity"] == seen["input_integrity"]
    assert receipt["reason"] == seen["reason"] and "labels.json" in receipt["reason"]
    assert _return(parent, child, status="failed") == receipt
    assert study_feedback.review_bindings(parent)[0]["input_integrity"] == seen["input_integrity"]
