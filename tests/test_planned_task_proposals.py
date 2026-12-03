"""Planning suggestions become exact contracts only through explicit Core selection."""
import copy
import json

import pytest

from core.planned_task_proposal import (
    ARTIFACT_TYPE, ArtifactReference, PlannedTask, ProposalPending, TaskProposal, read_proposal,
)
from core.task_contract import TaskContractLog, compute_digest
from core.tool_registry import execute
from tests.test_an_exact_prereg_binding_is_complete_at_contract_time import project  # noqa: F401

PREREG = """# Protocol
## Research Questions
### Q1: A declared question
- output_kind: evidence
- closure:
```yaml
- statement: Report the requested measurement with its evidence
```
"""
PLAN = """# Plan
## Computational Workflow
| Step ID | 任务类型 | 前置步骤 | 关键参数 | 产出 | 对应 falsifier |
| --- | --- | --- | --- | --- | --- |
| S1 | measurement | - | declared protocol | measurements | Q1 |
| S2 | observation | S1 | declared protocol | observations | Q1 |
| S3 | derivation | S2 | declared protocol | derivation | Q1 |
"""


def sources(producer, name="alpha"):
    prereg = producer.save_artifact("pre_registration", name, PREREG)
    producer.mark_frozen(prereg["id"])
    plan = producer.save_artifact("research_plan", "plan_" + name, PLAN)
    return prereg["id"], plan["id"]


def rows():
    return [
        {"key": mode, "objective": "Perform " + mode, "question_ids": ["Q1"],
         "workflow_step_ids": ["S" + str(index)], "intended_use": "scientific_evidence",
         "recommended_node": "analysis" if mode == "derivation" else "experiment", "modality": mode}
        for index, mode in enumerate(["measurement", "observation", "derivation"], 1)
    ]


async def publish(producer, refs, tasks=None, **kwargs):
    return await execute("publish_planned_task_proposal", producer,
        prereg_artifact_id=refs[0], research_plan_artifact_id=refs[1],
        planned_tasks=rows() if tasks is None else tasks, **kwargs)


async def accept(parent, reference, key, **kwargs):
    created = await execute("task", parent, action="create", title="Selected " + key)
    return await execute("task", parent, action="contract", task_id=created["task"]["id"],
                         proposal_reference=reference, planned_task_key=key, **kwargs)


@pytest.mark.asyncio
async def test_mixed_modalities_are_typed_exact_and_do_not_create_dispatches(project):
    parent, producer = project
    refs = sources(producer)
    result = await publish(producer, refs)
    assert result["status"] == "success", result
    proposal = read_proposal(parent, ArtifactReference.from_dict(result["reference"]))
    assert [item.modality for item in proposal.tasks] == ["measurement", "observation", "derivation"]
    assert all(item.question_ids == ("Q1",) for item in proposal.tasks)
    assert [item.workflow_step_ids for item in proposal.tasks] == [("S1",), ("S2",), ("S3",)]
    assert not (parent.project_root / "tasks" / "task_contract_revisions.jsonl").exists()
    document = proposal.as_dict()
    assert not any(forbidden in json.dumps(document) for forbidden in (
        '"run_id"', '"worker_id"', '"session_id"', '"task_instance_uuid"', '"status"'))
    receipt = await accept(parent, result["reference"], "measurement")
    assert receipt["status"] == "success", receipt
    contract = TaskContractLog(parent.project_root / "tasks").get(
        receipt["task_instance_uuid"], receipt["task_contract_digest"])
    assert contract.assignment.artifact_id == refs[0]
    assert contract.planned_task["task"]["workflow_step_ids"] == ["S1"]
    assert compute_digest(contract.as_dict()) == contract.digest


@pytest.mark.asyncio
async def test_two_preregs_with_repeated_question_ids_stay_in_separate_contracts(project):
    parent, producer = project
    first = await publish(producer, sources(producer, "alpha"))
    second = await publish(producer, sources(producer, "beta"))
    assert first["status"] == second["status"] == "success"
    a = await accept(parent, first["reference"], "measurement")
    b = await accept(parent, second["reference"], "derivation")
    assert a["status"] == b["status"] == "success", (a, b)
    assert a["task_contract_digest"] != b["task_contract_digest"]
    assert a["planned_task"]["prereg"]["artifact_id"] != b["planned_task"]["prereg"]["artifact_id"]
    assert a["planned_task"]["task"]["question_ids"] == b["planned_task"]["task"]["question_ids"]


@pytest.mark.asyncio
async def test_amendment_publishes_new_exact_version_without_rebinding_an_old_task(project):
    parent, producer = project
    refs = sources(producer)
    first = await publish(producer, refs)
    accepted = await accept(parent, first["reference"], "measurement")
    log = TaskContractLog(parent.project_root / "tasks")
    before = copy.deepcopy(log.get(accepted["task_instance_uuid"], accepted["task_contract_digest"]).as_dict())
    producer.save_artifact("pre_registration", "alpha", PREREG + "\nAmended protocol.\n",
                           amendment_reason="correct protocol")
    producer.mark_frozen(refs[0])
    second = await publish(producer, refs, amendment_reason="proposal follows protocol amendment")
    assert second["status"] == "success", second
    assert second["reference"]["artifact_id"] == first["reference"]["artifact_id"]
    assert int(second["reference"]["version"]) > int(first["reference"]["version"])
    assert int(second["prereg"]["version"]) > int(first["prereg"]["version"])
    assert second["prereg"]["content_hash"] != first["prereg"]["content_hash"]
    assert log.get(accepted["task_instance_uuid"], accepted["task_contract_digest"]).as_dict() == before
    repeated = await publish(producer, refs)
    assert repeated["reference"] == second["reference"]
    assert len(producer.artifact_versions(first["reference"]["artifact_id"])) == 2


@pytest.mark.asyncio
async def test_missing_mapping_and_missing_selection_are_pending_without_a_contract(project):
    parent, producer = project
    refs = sources(producer)
    published = await publish(producer, refs, tasks=[])
    assert published["proposal_status"] == "pending", published
    blocked = await accept(parent, published["reference"], "measurement")
    assert blocked["status"] == "pending"
    assert blocked["reason_code"] == "planned_task_mapping_pending"
    assert not TaskContractLog(parent.project_root / "tasks").all_revisions()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unknown_question", "unknown_step", "duplicate_key", "concrete_run"])
async def test_invalid_or_ambiguous_scientific_mapping_is_not_published(project, change):
    _, producer = project
    refs = sources(producer)
    tasks = rows()
    if change == "unknown_question":
        tasks[0]["question_ids"] = ["Q2"]
    elif change == "unknown_step":
        tasks[0]["workflow_step_ids"] = ["S4"]
    elif change == "duplicate_key":
        tasks[1]["key"] = tasks[0]["key"]
    else:
        tasks[0]["run_id"] = "forged_concrete_dispatch"
    result = await publish(producer, refs, tasks=tasks)
    assert result["status"] in {"pending", "error"}, result
    assert not producer.list_artifacts(ARTIFACT_TYPE, own_only=True)


def test_legacy_contract_digest_does_not_gain_a_default_scope_field():
    from core.task_contract import TaskContractRevision

    old = {"task_instance_uuid": "old", "revision": 1, "digest": "", "parent_revision_digest": "",
           "objective_digest": "", "intended_use": "", "target_node": "experiment",
           "prereg_assignment": None, "actor": "test", "reason": "", "relation": "", "at": ""}
    old["digest"] = compute_digest(old)
    assert TaskContractRevision(**old).as_dict() == old
    assert compute_digest({**old, "planned_task": None}) == old["digest"]


def test_ordinary_research_has_no_unrequested_assignment(project):
    from core.planned_task_proposal import handoff_for_state

    _, author = project
    sources(author)
    assert handoff_for_state(author) is None
