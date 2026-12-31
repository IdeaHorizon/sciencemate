"""Publish Analysis's versioned recommendation, without creating concrete tasks."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from core.artifact_capabilities import save_typed_artifact
from core.ledger import record_version
from core.planned_task_proposal import (
    ARTIFACT_TYPE,
    INTENDED_USES,
    MODALITIES,
    ArtifactReference,
    PlannedTask,
    ProposalPending,
    TaskProposal,
)
from core.prereg_commitments import declared_question_ids
from core.state import State
from core.task_contract import PreregAssignmentUnresolved, resolve_exact_prereg
from core.tool_registry import ToolDefinition, register_tool

from .workflow_science import parse_task_rows_for_science


def _workflow_reference(state, artifact_id, version, content_hash):
    if not artifact_id:
        raise ProposalPending(
            "workflow_selection_required", "Select an explicit research_plan artifact"
        )
    if content_hash and not version:
        raise ProposalPending(
            "workflow_selection_required", "A workflow hash also requires an exact version"
        )
    head = state.artifact_head(artifact_id)
    if head is None:
        raise ProposalPending("proposal_source_unavailable", "Selected workflow is unavailable")
    wanted = str(version or head.version)
    record = next(
        (r for r in state.artifact_versions(artifact_id) if str(record_version(r)) == wanted), None
    )
    if record is None:
        raise ProposalPending(
            "proposal_source_unavailable", "Selected workflow version is unavailable"
        )
    return ArtifactReference(artifact_id, wanted, content_hash or record.get("content_hash"))


async def publish_planned_task_proposal(
    state: State,
    prereg_artifact_id: str,
    research_plan_artifact_id: str,
    planned_tasks: list[dict] | None = None,
    prereg_version: str = "",
    prereg_content_hash: str = "",
    workflow_version: str = "",
    workflow_content_hash: str = "",
    proposal_name: str = "",
    amendment_reason: str = "",
    **_: Any,
) -> dict:
    try:
        binding, _source = resolve_exact_prereg(
            state, prereg_artifact_id, version=prereg_version, content_hash=prereg_content_hash
        )
        prereg = ArtifactReference(binding.artifact_id, binding.version, binding.content_hash)
        prereg_record = prereg.read(state, artifact_type="pre_registration")
        workflow = _workflow_reference(
            state, research_plan_artifact_id, workflow_version, workflow_content_hash
        )
        plan_record = workflow.read(state, artifact_type="research_plan", frozen=False)
        questions = declared_question_ids(prereg_record)
        stats = {}
        rows = parse_task_rows_for_science(plan_record["content"], stats=stats)
        steps = {row.step_id for row in rows}
        if stats.get("duplicate_step_ids"):
            raise ProposalPending(
                "workflow_mapping_ambiguous",
                "Workflow step keys have conflicting definitions",
                workflow_step_ids=stats["duplicate_step_ids"],
            )
        if not isinstance(planned_tasks, (list, type(None))):
            raise ProposalPending("proposal_invalid", "planned_tasks must be a typed list")
        tasks = []
        for raw in planned_tasks or []:
            if not isinstance(raw, dict):
                raise ProposalPending("proposal_invalid", "Each planned task must be a JSON object")
            if not questions or not raw.get("question_ids"):
                raise ProposalPending(
                    "question_mapping_invalid",
                    (
                        "Choose at least one ID from available_questions."
                        if questions else
                        "Select a frozen protocol with declared questions or freeze a revision. "
                        "Use ### Q1 under ## Research Questions or question_ids in metadata."
                    ),
                    available_questions=sorted(questions),
                    prereg=prereg.as_dict(),
                )
            if "declaration" in raw:
                raise ProposalPending("proposal_invalid", "Select a test_id. Core supplies the declaration.")
            if "test_id" in raw:
                from core.formal_study import FORMAL_USE, declaration_for
                if raw.get("intended_use") not in ("scientific_evidence", FORMAL_USE):
                    raise ProposalPending("proposal_invalid", "A prospective test requires scientific use.")
                test = declaration_for(state, prereg, raw["test_id"])
                raw = {**raw, "intended_use": FORMAL_USE, "declaration": test["declaration"]}
            row = PlannedTask.from_dict({"depends_on": [], "artifact_dependencies": [], **raw})
            if set(row.question_ids) - set(questions):
                raise ProposalPending(
                    "question_mapping_invalid",
                    "Selected questions are outside the exact prereg",
                    planned_task_key=row.key,
                    available_questions=sorted(questions),
                )
            if set(row.workflow_step_ids) - steps:
                raise ProposalPending(
                    "workflow_mapping_invalid",
                    "Selected steps are outside the exact workflow",
                    planned_task_key=row.key,
                    available_steps=sorted(steps),
                )
            for dependency in row.artifact_dependencies:
                dependency.read(state)
            tasks.append(row)
        proposal = TaskProposal(prereg, workflow, tuple(tasks))
        body = json.dumps(
            proposal.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        name = proposal_name or "for_" + prereg.artifact_id
        # Idempotent publication and recovery of a saved-but-not-frozen record
        # use the same artifact owner, not another proposal cache.
        from core.paths import home
        from shared.lib.filelock import exclusive

        # Keep selection, save and pin together. A parallel proposal must
        # never be frozen or returned as this publication's reference.
        key = hashlib.sha256(str(state.project_worktree or state.root).encode()).hexdigest()
        with exclusive(home() / "locks" / "planned-task-proposals" / key):
            existing = next(
                (
                    item
                    for item in state.list_artifacts(ARTIFACT_TYPE)
                    if item["name"] == name
                ),
                None,
            )
            if existing is None or (state.read_artifact(existing["id"]) or {}).get("content") != body:
                saved = save_typed_artifact(
                    state,
                    artifact_type=ARTIFACT_TYPE,
                    name=name,
                    content=body,
                    metadata={"schema": proposal.as_dict()["schema"]},
                    amendment_reason=amendment_reason or None,
                )
                aid = saved["id"]
            else:
                aid = existing["id"]
            head = state.artifact_head(aid)
            if not (head.frozen and head.frozen_version == head.version):
                state.mark_frozen(aid)
            head = state.artifact_head(aid)
            reference = ArtifactReference(aid, head.version, head.sha256)
            if reference.content_hash != hashlib.sha256(body.encode()).hexdigest():
                raise ProposalPending("proposal_changed", "The selected proposal changed during publication.")
        return {
            "status": "success",
            "proposal_status": "pending" if proposal.pending_reasons else "ready",
            "reference": reference.as_dict(),
            "prereg": prereg.as_dict(),
            "workflow": workflow.as_dict(),
            "planned_task_keys": [task.key for task in tasks],
            "pending_reasons": list(proposal.pending_reasons),
            "hint": (
                "Core 接收时显式选择 proposal reference 与 planned_task_key；"
                "此工具没有创建任务或运行。"
            ),
        }
    except ProposalPending as exc:
        return exc.as_dict()
    except PreregAssignmentUnresolved as exc:
        return {
            "status": "pending",
            "reason_code": "proposal_prereg_unresolved",
            "detail": str(exc),
            "facts": exc.detail,
        }


_REF_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "artifact_id": {"type": "string"},
        "version": {"type": "string"},
        "content_hash": {"type": "string"},
    },
    "required": ["artifact_id", "version", "content_hash"],
}

register_tool(
    ToolDefinition(
        name="publish_planned_task_proposal",
        description=(
            "plan/revise：将已冻结 prereg 与确切 research_plan 版本的计划工作发布为类型化建议。"
            "每个 stable key 写出 question/step 子集、用途、推荐 executor/modality 和依赖。"
            "验证性实验选择 record_prospective_test 返回的 test_id，平台绑定判据；其他任务不获得验证性资格。"
            "amend 后发布新版；旧任务仍引用原协议。空映射发布 pending，交 Core/用户补选择。"
            "Core 通过 task(action='contract', proposal_reference=..., planned_task_key=...) 接收；"
            "Analysis 不创建具体 task/run，也不改变任务状态。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "prereg_artifact_id": {"type": "string"},
                "research_plan_artifact_id": {"type": "string"},
                "prereg_version": {"type": "string"},
                "prereg_content_hash": {"type": "string"},
                "workflow_version": {"type": "string"},
                "workflow_content_hash": {"type": "string"},
                "proposal_name": {"type": "string"},
                "amendment_reason": {"type": "string"},
                "planned_tasks": {
                    "type": "array",
                    "maxItems": 128,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "key": {"type": "string"},
                            "objective": {"type": "string"},
                            "test_id": {"type": "string", "description": "Required for confirmatory measurements."},
                            "question_ids": {"type": "array", "items": {"type": "string"}},
                            "workflow_step_ids": {"type": "array", "items": {"type": "string"}},
                            "intended_use": {"type": "string", "enum": list(INTENDED_USES)},
                            "recommended_node": {"type": "string"},
                            "modality": {"type": "string", "enum": list(MODALITIES)},
                            "depends_on": {"type": "array", "items": {"type": "string"}},
                            "artifact_dependencies": {"type": "array", "items": _REF_SCHEMA},
                        },
                        "required": [
                            "key",
                            "objective",
                            "question_ids",
                            "workflow_step_ids",
                            "intended_use",
                            "recommended_node",
                            "modality",
                        ],
                    },
                },
            },
            "required": ["prereg_artifact_id", "research_plan_artifact_id"],
        },
        allowed_node_types=["analysis"],
        risk_level="low",
    ),
    publish_planned_task_proposal,
)
