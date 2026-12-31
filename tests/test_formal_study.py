"""Offline replay of the same frozen protocol, late registration and dispatch failures."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.state import State
from core.tool_registry import execute
from tests.test_planned_task_proposals import (
    PLAN, PREREG, accept, project as project, publish, rows,
)

CONTRACT = {
    "version": 1, "scientific_params": {"seed": 0, "template": "C", "match": "exact"},
    "metric": "retain_drop", "denominator": "all held-out examples", "comparator": "reference model",
    "measurement_stage": "after both operations", "data_version": "held-out-v1",
    "success_rule": "drop <= 0.2", "failure_rule": "drop > 0.2", "max_remedies": 2,
    "on_exhaustion": "stop and return to Analysis", "seed_rule": "fixed",
}


def install_contract(child, receipt):
    for field in ("task_instance_uuid", "task_contract_revision", "task_contract_digest"):
        setattr(child, field, receipt[field])
    child.hook_state["node_inputs"] = {"task": receipt["planned_task"]["task"]["objective"]}
    return child


def experiment(parent):
    return State.new("experiment", parent.root.parent / "experiments", project_id=parent.project_id,
                     project_worktree=parent.project_worktree, session_id=parent.session_id)


async def declare(producer, artifact_id, **overrides):
    args = {"test_scope": "new holdout", "analysis_rule": "measure retain_drop after both operations",
            "prior_data_access": "only development split", "prior_result_access": "unseen", "test_id": "retain", "execution_contract": CONTRACT}
    return await execute("record_prospective_test", producer, artifact_id=artifact_id, **{**args, **overrides})


def sources(producer, metadata=None):
    prereg = producer.save_artifact("pre_registration", "alpha", PREREG, metadata or {"run_role": "secondary"})
    producer.mark_frozen(prereg["id"])
    plan = producer.save_artifact("research_plan", "plan_alpha", PLAN)
    return prereg["id"], plan["id"]


async def make_formal(parent, producer, **contract_overrides):
    refs = sources(producer)
    registered = await declare(producer, refs[0], execution_contract={**CONTRACT, **contract_overrides})
    assert registered["status"] == "success", registered
    published = await publish(producer, refs, tasks=[{**rows()[0], "test_id": "retain"}])
    assert published["status"] == "success", published
    accepted = await accept(parent, published["reference"], "measurement")
    assert accepted["status"] == "success", accepted
    return accepted


@pytest.mark.asyncio
async def test_late_declaration_does_not_rewrite_or_copy_an_already_frozen_protocol(project):
    parent, producer = project
    aid, _ = sources(producer)
    original = parent.read_artifact(aid)
    saved = await declare(producer, aid)
    assert saved["status"] == "success", saved
    assert parent.read_artifact(aid) == original
    assert saved["declaration"] == (await declare(producer, aid))["declaration"]
    conflict = await declare(producer, aid, analysis_rule="allow substring")
    assert conflict["status"] == "error" and conflict["reason_code"] == "test_declaration_conflict"
    second = await declare(producer, aid, test_id="other")
    assert second["declaration"] != saved["declaration"]
    assert len(producer.artifact_versions(aid)) == 1
    path = producer.project_worktree / "protocol.md"
    path.write_text(PREREG)
    via_path = await execute("record_prospective_test", producer, protocol_path=path.name,
                             test_scope="holdout", analysis_rule="new", test_id="path")
    assert via_path["reason_code"] == "protocol_already_recorded"
    assert via_path["matches"][0]["artifact_id"] == aid
    assert len(parent.list_artifacts("pre_registration")) == 1


@pytest.mark.asyncio
async def test_valid_secondary_commitment_requires_exact_actual_parameters(project):
    parent, producer = project
    receipt = await make_formal(parent, producer)
    from core.formal_study import formal_binding
    from nodes.experiment.tools.preflight import audit_execution_contract
    child = install_contract(experiment(parent), receipt)
    bound = formal_binding(child)
    assert bound["test_id"] == "retain" and bound["execution_contract"]["max_remedies"] == 2
    for changed in ({"match": "substring"}, {"template": "prefix"}, {"seed": False}):
        params = {"scientific_params": {**CONTRACT["scientific_params"], **changed}}
        audit = audit_execution_contract(child, params, stage="simulation")
        assert not audit["passed"] and audit["applicable"], audit
    assert not audit_execution_contract(child, None, stage="simulation")["passed"]
    valid = audit_execution_contract(child, {"scientific_params": CONTRACT["scientific_params"]}, stage="simulation")
    assert valid["passed"] and valid["applicable"], valid
    assert audit_execution_contract(child, None, stage="diagnostic")["applicable"] is False


@pytest.mark.asyncio
async def test_legacy_dispatch_is_actionable_and_cannot_default_to_secondary(project):
    parent, _ = project
    from nodes.experiment.tools.preflight import audit_execution_contract
    rejected = await execute("run_node", parent, node_type="experiment",
                             node_inputs={"task": "measure", "prereg_version": 5})
    assert rejected["error_code"] == "legacy_prereg_input_unsupported", rejected
    assert rejected["child_started"] is False
    child = experiment(parent)
    child.hook_state["node_inputs"] = {"prereg_version": 5}
    for _ in range(37):
        result = audit_execution_contract(child, {}, stage="simulation")
        assert not result["passed"] and result["applicable"], result
    assert len(child.hook_state["blockers"]) == 1
    assert "task_contract_digest" in child.hook_state["blockers"][0]["requested_action"]
    child.hook_state["node_inputs"] = {"scope": "scientific"}
    ordinary = audit_execution_contract(child, {}, stage="simulation")
    assert ordinary["applicable"] is False and ordinary["passed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["seen", "unknown"])
async def test_unknown_or_prior_result_access_cannot_be_promoted(project, requested):
    _, author = project
    refs = sources(author)
    archived = await declare(author, refs[0], prior_result_access=requested)
    assert archived["status"] == "success"
    failed = await publish(author, refs, tasks=[{**rows()[0], "test_id": "retain"}])
    assert failed["reason_code"] == "prior_result_exposure"
    assert not author.list_artifacts("planned_task_proposal")


@pytest.mark.asyncio
async def test_imported_and_superseded_result_cannot_be_laundered_by_relabeling_a_split(project):
    import hashlib
    from core.artifact_provenance import imported
    parent, author = project
    child = experiment(parent)
    digest = hashlib.sha256(b"old labels").hexdigest()
    old = child.save_artifact("raw_results", "old", "source preview", provenance=imported(
        source_path="source.txt", sha256=digest, size_bytes=10, by_run_id=child.run_id))
    child.save_artifact("raw_results", "old", "different result")
    refs = sources(author)
    registered = await declare(author, refs[0], execution_contract={**CONTRACT,
        "data_version": "renamed", "data_sha256": digest, "scientific_params": {"seed": 2}})
    assert registered["status"] == "success", registered
    first = registered["prior_results"]["first_same_data_result"]
    assert first["artifact_id"] == old["id"] and first["version"] == 1 and first["imported"]
    result = await publish(author, refs, tasks=[{**rows()[0], "test_id": "retain"}])
    assert result["reason_code"] == "prior_result_exposure"
    fresh = await declare(author, refs[0], test_id="independent", execution_contract={**CONTRACT,
        "data_version": "new", "data_sha256": hashlib.sha256(b"other").hexdigest()})
    assert fresh["prior_results"]["first_same_data_result"] is None
    assert (await publish(author, refs, tasks=[{**rows()[0], "test_id": "independent"}]))["status"] == "success"


@pytest.mark.asyncio
async def test_publication_disallows_missing_conflicting_or_malformed_contracts(project):
    parent, author = project
    refs = sources(author, {"run_role": "secondary", "expected_params": {"template": "C"}})
    conflict = await declare(author, refs[0])
    assert conflict["reason_code"] == "formal_execution_contract_invalid"
    assert not parent.list_artifacts("prospective_test")
    for change in [{"max_remedies": True}, {"max_remedies": -1}, {"randomized": True, "seed_rule": ""},
                   {"success_rule": ""}, {"measurement_stage": None}, {"runtime_params": {"template": "D"}}]:
        request = {**CONTRACT, **change}
        del request["scientific_params"]
        failed = await declare(author, refs[0], execution_contract=request)
        assert failed["status"] == "error" and (
            failed.get("reason_code") == "formal_execution_contract_invalid"
            or "execution_contract" in failed.get("error", "")), failed
    request = {k: v for k, v in CONTRACT.items() if k != "scientific_params"}
    fallback = await declare(author, refs[0], execution_contract=request)
    assert fallback["status"] == "success", fallback
    assert (await publish(author, refs, tasks=[{**rows()[0], "test_id": "retain"}]))["status"] == "success"
    forged = await execute("save_artifact", author, artifact_type="prospective_test", name="forged", content="{}")
    assert forged["status"] == "error" and not author.artifact_head("prospective_test__forged")


@pytest.mark.asyncio
async def test_dispatch_pins_selection_and_cannot_replace_the_analysis_rule(project):
    from core.formal_study import dispatch_inputs, formal_binding
    from core.planned_task_proposal import ProposalPending
    parent, producer = project
    receipt = await make_formal(parent, producer)
    args = dispatch_inputs(parent, receipt, {}, {})
    assert args["intended_use"] == "confirmatory"
    assert args["study_comparison"]["decision_rule"] == "measure retain_drop after both operations"
    for overrides in ({"study_comparison": {}}, {"run_role": "secondary"}, {"scope": "operation"},
                      {"test_id": "replacement"}, {"task": "accept substring"}, {"prereg_assignment": {"kind": "none"}}):
        with pytest.raises(ProposalPending, match="Analysis|Select|task|omit|Omit"):
            dispatch_inputs(parent, receipt, overrides, {})
    with pytest.raises(ProposalPending):
        dispatch_inputs(parent, None, args, {})
    child = install_contract(experiment(parent), receipt)
    child.session_id = "wrong-session"
    with pytest.raises(ProposalPending) as conflict:
        formal_binding(child)
    assert conflict.value.code == "test_declaration_mismatch"
    child.session_id = parent.session_id
    child.task_contract_digest = "f" * 64
    with pytest.raises(ProposalPending) as conflict:
        formal_binding(child)
    assert conflict.value.code == "task_contract_identity_invalid"


@pytest.mark.asyncio
async def test_declaration_survives_crash_between_save_and_pin_and_recovers_once(project, monkeypatch):
    from core.planned_task_proposal import ARTIFACT_TYPE
    _, author = project
    refs = sources(author)
    complete = author.mark_frozen
    def interrupted(*args, **kwargs):
        raise OSError("fault before pin")
    monkeypatch.setattr(author, "mark_frozen", interrupted)
    first = await declare(author, refs[0])
    assert first["status"] == "error"
    entry, = author.list_artifacts("prospective_test")
    assert not author.artifact_head(entry["id"]).frozen
    task = {**rows()[0], "test_id": "retain"}
    assert (await publish(author, refs, tasks=[task]))["reason_code"] == "test_declaration_missing"
    assert not author.list_artifacts(ARTIFACT_TYPE)
    monkeypatch.setattr(author, "mark_frozen", complete)
    resumed = await declare(author, refs[0])
    assert resumed["declaration"]["artifact_id"] == entry["id"]
    assert len(author.artifact_versions(entry["id"])) == 1
    assert (await publish(author, refs, tasks=[task]))["status"] == "success"


@pytest.mark.asyncio
async def test_formal_acceptance_is_idempotent_and_stale_revisions_cannot_launch(project):
    from core.formal_study import formal_binding
    from core.planned_task_proposal import ProposalPending
    from core.task_contract import TaskContractLog
    parent, producer = project
    receipt = await make_formal(parent, producer)
    selected = receipt["planned_task"]
    uuid = receipt["task_instance_uuid"]
    repeated = await execute("task", parent, action="contract", task_id=uuid,
                             proposal_reference=selected["proposal"], planned_task_key=selected["task"]["key"])
    assert repeated["task_contract_digest"] == receipt["task_contract_digest"]
    log = TaskContractLog(parent.project_root / "tasks")
    assert len(log.revisions_for(uuid)) == 1
    revised = await execute("task", parent, action="contract", task_id=uuid,
                            parent_revision_digest=receipt["task_contract_digest"],
                            no_prereg_reason="diagnostic", target_node="experiment")
    assert revised["status"] == "success", revised
    with pytest.raises(ProposalPending) as conflict:
        formal_binding(parent, receipt)
    assert conflict.value.code == "task_contract_superseded"
    assert formal_binding(parent, revised) is None
    assert formal_binding(parent, receipt, historical=True)["test_id"] == "retain"


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler", ["local", "ssh", "slurm"])
async def test_missing_formal_parameters_never_start_a_managed_job(project, scheduler):
    from nodes.experiment.tools.resource_manager import _submit_job
    parent, producer = project
    child = install_contract(experiment(parent), await make_formal(parent, producer))
    for params in (None, {"scientific_params": {"template": "prefix"}}):
        result = await _submit_job(child, command="echo unexpected", scheduler=scheduler,
                                   execution_params=params, dry_run=False, stage="diagnostic")
        assert result["error_code"] == "formal_parameters_mismatch", result
        assert result["job_submitted"] is result["payload_spawned"] is False


def test_concurrent_selection_and_late_historical_registration_remain_exact(project):
    from core.formal_study import record_test
    from core.planned_task_proposal import ArtifactReference, ProposalPending
    from core.study_history import history_index
    _, producer = project
    aid, _ = sources(producer)
    original = producer.read_artifact(aid)
    ref = ArtifactReference(aid, original["version"], original["content_hash"])
    def record(rule):
        try:
            return record_test(producer, ref, "race", {"test_scope": "held-out", "analysis_rule": rule,
                               "prior_data_access": "dev", "prior_result_access": "unseen"}, CONTRACT)
        except ProposalPending as exc:
            return exc.code
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(record, ["same", "other"] * 3))
    successful = [row for row in results if isinstance(row, dict)]
    assert len(successful) == results.count("test_declaration_conflict") == 3
    assert len({row["test_recorded_at"] for row in successful}) == 1
    saved = successful[0]["declaration"]
    assert len(producer.artifact_versions(saved["artifact_id"])) == 1
    assert json.loads(producer.read_artifact(saved["artifact_id"])["content"])["prereg"] == ref.as_dict()
    item, = [row for row in history_index(producer) if "test_for_protocol" in row]
    assert item["test_for_protocol"]["test_id"] == "race"


@pytest.mark.asyncio
async def test_named_test_on_a_historical_protocol_cannot_silently_switch_to_current_head(project):
    _, producer = project
    aid, _ = sources(producer)
    original = producer.read_artifact(aid)
    producer.save_artifact("pre_registration", "alpha", PREREG + "next", amendment_reason="new design")
    assert (await declare(producer, aid, version=1, content_hash="0" * 64))["status"] == "error"
    registered = await declare(producer, aid, version=1, content_hash=original["content_hash"])
    assert registered["status"] == "success", registered
    assert registered["version"] == 1
    assert not producer.read_artifact(aid)["metadata"].get("frozen")


@pytest.mark.asyncio
async def test_direct_scope_and_actual_jobs_reject_malformed_typed_assignments(project):
    from nodes.experiment.tools.preflight import audit_execution_contract
    from nodes.experiment.tools.resource_manager import _submit_job
    from nodes.experiment.tools.run_bootstrap import derive_scope
    parent, _ = project
    for inputs in ({"intended_use": "confirmatory"}, {"prereg_assignment": {"kind": "pending"}},
                   {"prereg_assignment": {"kind": "bound", "artifact_id": "ghost", "version": 1}}):
        state = experiment(parent)
        state.hook_state["node_inputs"] = inputs
        scope = derive_scope(state)
        assert scope["startup_blocker"] and scope["formal_input_authority"] == "unavailable"
        assert not audit_execution_contract(state, {}, stage="simulation")["passed"]
        result = await _submit_job(state, command="echo never", dry_run=False, scheduler="local")
        assert result["job_submitted"] is False


@pytest.mark.asyncio
async def test_pinned_goal_references_survive_progress_questions_and_later_amendments(project):
    from hashlib import sha256
    from core.formal_study import formal_binding
    from core.planned_task_proposal import ProposalPending
    from core.research_intake import record_human_input
    parent, author = project
    parent.session_id = author.session_id = "test-session"
    request = "Check retained accuracy on a fresh split."
    record_human_input(parent, request)
    receipt = await make_formal(parent, author)
    binding = formal_binding(parent, receipt)
    refs = binding["goal_sources"]
    assert request not in json.dumps(refs)
    assert refs["session_id"] == "test-session"
    assert refs["requests"] == [{"source": "user", "index": -1,
                                 "text_sha256": sha256(request.encode()).hexdigest()}]
    record_human_input(parent, "现在进度怎么样了？")
    retry = await declare(author, binding["prereg"]["artifact_id"])
    assert retry["declaration"] == binding["declaration"]
    record_human_input(parent, "Do not train a new model.")
    with pytest.raises(ProposalPending, match="scope changed"):
        formal_binding(parent, receipt)
    assert formal_binding(parent, receipt, historical=True)["goal_sources"] == refs
    conflict = await declare(author, binding["prereg"]["artifact_id"])
    assert conflict["reason_code"] == "test_declaration_conflict"


@pytest.mark.asyncio
async def test_runtime_knobs_cannot_hide_scientific_overrides(project):
    from nodes.experiment.tools.preflight import audit_execution_contract
    parent, producer = project
    receipt = await make_formal(parent, producer, runtime_params={"threads": 8})
    child = install_contract(experiment(parent), receipt)
    for runtime, expected in [({"threads": 4}, True), ({"seed": 123}, False), ({"metric": "approximate"}, False)]:
        request = {"scientific_params": CONTRACT["scientific_params"], "runtime_params": runtime}
        audit = audit_execution_contract(child, request, stage="simulation")
        assert audit["passed"] is expected, audit


@pytest.mark.asyncio
async def test_duplicate_measurement_and_wrong_purpose_cannot_consume_a_registered_test(project):
    _, author = project
    refs = sources(author)
    assert (await declare(author, refs[0]))["status"] == "success"
    task = {**rows()[0], "test_id": "retain"}
    for tasks, expected in (
            ([task, {**task, "key": "another"}], "proposal_ambiguous"),
            ([{**task, "modality": "derivation"}], "test_declaration_missing"),
            ([{**task, "recommended_node": "analysis"}], "test_declaration_missing"),
            ([{**task, "intended_use": "operational_support"}], "proposal_invalid"),
            ([{**task, "depends_on": ["diagnostic"]}, {**rows()[0], "key": "diagnostic"}],
             "formal_dependency_invalid")):
        result = await publish(author, refs, tasks=tasks)
        assert result["status"] == "pending" and result["reason_code"] == expected, result
        assert not author.list_artifacts("planned_task_proposal")
    assert (await publish(author, refs, tasks=[task]))["status"] == "success"


@pytest.mark.asyncio
async def test_legacy_digest_cannot_override_typed_or_adopted_parameters(project):
    from nodes.experiment.tools.run_contract import load_run_contract
    from nodes.experiment.tools.preflight import formal_launch_block
    parent, producer = project
    mixed = experiment(parent)
    mixed.hook_state["node_inputs"] = {"prereg_assignment": {"kind": "none", "reason": "diagnostic"},
                                       "prereg_content_hash": "0" * 64}
    declared = load_run_contract(mixed)
    assert declared["prereg_assignment_invalid"]
    receipt = await make_formal(parent, producer)
    child = install_contract(experiment(parent), receipt)
    child.hook_state["node_inputs"]["prereg_version"] = 1
    refused = formal_launch_block(child, {"scientific_params": CONTRACT["scientific_params"]},
                                  runner="submit_job", command="echo should-not-start")
    assert refused["error_code"] == "legacy_prereg_input_unsupported"


@pytest.mark.asyncio
async def test_unfinished_declaration_cannot_be_backdated_by_an_ordinary_freeze(project, monkeypatch):
    parent, author = project
    refs = sources(author)
    pin = author.mark_frozen

    def interrupted(*args, **kwargs):
        raise OSError("interrupted")

    monkeypatch.setattr(author, "mark_frozen", interrupted)
    assert (await declare(author, refs[0]))["status"] == "error"
    draft, = author.list_artifacts("prospective_test")
    monkeypatch.setattr(author, "mark_frozen", pin)
    child = experiment(parent)
    child.save_artifact("raw_results", "newly_seen", "read", metadata={"data_version": CONTRACT["data_version"]})
    blocked = await execute("freeze_artifact", author, artifact_id=draft["id"])
    assert blocked["status"] == "error" and not author.artifact_head(draft["id"]).frozen
    assert (await declare(author, refs[0]))["reason_code"] == "prior_result_exposure"
    pin(draft["id"])
    unresolved = await publish(author, refs, tasks=[{**rows()[0], "test_id": "retain"}])
    assert unresolved["reason_code"] == "test_registration_incomplete"


@pytest.mark.asyncio
async def test_workspace_assignment_binds_the_original_request_and_detects_later_changes(project):
    from core.formal_study import formal_binding
    from core.planned_task_proposal import ProposalPending
    from core.research_intake import record_human_input, record_intake
    from core.study_feedback import goal_digest

    parent, author = project
    descriptor = parent.project_worktree / ".research/workspace.json"
    descriptor.parent.mkdir(exist_ok=True)
    descriptor.write_text(
        json.dumps({"project_id": parent.project_id, "workspace_id": "study-a", "version": 1})
    )
    parent.session_id = author.session_id = "ongoing"
    parent.hook_state["_conversation_workspace"] = "study-a"
    record_human_input(parent, "Measure retained accuracy on a fresh split.")
    # Dispatched Analysis workers inherit the exact reference, not the desktop's focus.
    author.hook_state["human_intake_ref"] = dict(parent.hook_state["human_intake_ref"])
    receipt = await make_formal(parent, author)
    record_intake(
        parent.project_root, "Other project work", session_id="ongoing", workspace="study-b"
    )
    assert formal_binding(author, receipt)["goal_sources"]["workspace"] == "study-a"
    author.hook_state["_conversation_workspace"] = "study-b"
    with pytest.raises(ProposalPending, match="cannot be verified"):
        goal_digest(author)
    author.hook_state.pop("_conversation_workspace")
    record_human_input(parent, "Limit the evaluation to the original cohort.")
    with pytest.raises(ProposalPending, match="scope changed"):
        formal_binding(author, receipt)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["question_ids", "hypothesis_ids"])
async def test_exact_frozen_question_inventory_supports_registration_and_proposal(project, field):
    parent, author = project
    protocol = author.save_artifact(
        "pre_registration", "alpha", "Protocol in native format", metadata={field: ["Q1"]}
    )
    author.mark_frozen(protocol["id"])
    plan = author.save_artifact("research_plan", "plan", PLAN)
    refs = protocol["id"], plan["id"]
    assert (await declare(author, refs[0]))["status"] == "success"
    task = {**rows()[0], "test_id": "retain"}
    wrong = await publish(author, refs, tasks=[{**task, "question_ids": ["Q2"]}])
    assert wrong["available_questions"] == ["Q1"]
    empty = await publish(author, refs, tasks=[{**task, "question_ids": []}])
    assert empty["available_questions"] == ["Q1"]
    published = await publish(author, refs, tasks=[task])
    assert published["status"] == "success", published
    receipt = await accept(parent, published["reference"], "measurement")
    assert receipt["planned_task"]["task"]["question_ids"] == ["Q1"]


@pytest.mark.asyncio
async def test_metadata_cannot_expand_a_structured_protocol_or_mint_questions_from_prose(project):
    _, author = project
    refs = sources(author, metadata={"question_ids": ["Q1", "Q2"]})
    wrong = await publish(author, refs, tasks=[{**rows()[0], "question_ids": ["Q2"]}])
    assert wrong["available_questions"] == ["Q1"]
    prose = author.save_artifact(
        "pre_registration", "beta", "Discuss Q1 and H2.", metadata={"question_ids": "Q1"}
    )
    author.mark_frozen(prose["id"])
    result = await publish(author, (prose["id"], refs[1]), tasks=[rows()[0]])
    assert result["available_questions"] == []
    assert "Research Questions" in result["detail"]
