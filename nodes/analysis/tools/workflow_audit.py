"""Read-only computational workflow diagnostics on one explicitly selected plan."""
from __future__ import annotations

from typing import Any

from core.ledger import sha256_text
from core.project_workspace import ProjectWorkspaceError
from core.state import State
from core.tool_registry import ToolDefinition, register_tool

from .artifact_staging import read_selected_draft
from .workflow_science import format_science_report, validate_workflow_science


WORKFLOW_SOURCE_PROPERTIES = {
    "content": {"type": "string", "description": "Exact plan text to inspect."},
    "draft_path": {"type": "string", "description": "Explicit plan file, such as the staged_file returned by stage_analysis_draft."},
    "artifact_id": {"type": "string", "description": "Published research_plan ID. Supply its artifact_version as well."},
    "artifact_version": {"type": "integer", "minimum": 1},
}


def resolve_workflow_source(state: State, content: str | None = None, draft_path: str | None = None,
                            artifact_id: str | None = None, artifact_version: int | None = None) -> tuple[str, dict]:
    has_text = bool(content and content.strip())
    has_published = artifact_id is not None or artifact_version is not None
    if sum((has_text, bool(draft_path), has_published)) != 1:
        raise ValueError("Select the plan to inspect: content, draft_path, or artifact_id with artifact_version.")
    if has_published:
        if not artifact_id or type(artifact_version) is not int or artifact_version < 1:
            raise ValueError("A published plan requires its artifact_id and positive integer artifact_version.")
        record = state.read_artifact(artifact_id)
        if record and record["version"] != artifact_version:
            record = next((r for r in state.artifact_versions(artifact_id)
                           if r["version"] == artifact_version), None)
        if not record or record.get("type") != "research_plan":
            raise ValueError(f"Research plan {artifact_id} version {artifact_version} is unavailable.")
        body = record.get("content") or ""
        if not body.strip() or sha256_text(body) != record.get("content_hash"):
            raise ValueError(f"Could not verify the saved bytes of {artifact_id} version {artifact_version}.")
        origin = {"kind": "published_plan", "artifact_id": artifact_id, "artifact_version": artifact_version}
    elif draft_path:
        body = read_selected_draft(state, draft_path)
        origin = {"kind": "file", "path": draft_path}
    else:
        body = content or ""
        origin = {"kind": "inline"}
    if not body.strip():
        raise ValueError("The selected plan is empty.")
    return body, {**origin, "sha256": sha256_text(body)}


def inspect_workflow_science(body: str) -> dict:
    # #157：stats 让 agent/人工看得见"框架到底审了哪几张表"——否则错误数不降时
    # 只能猜是不是自己改的地方不对（实测 agent 反复重写合格的表，19→18→18 空转
    # 31 轮）。也便于在同一 error 集合连续出现时安全停手。
    stats: dict[str, Any] = {}
    report = validate_workflow_science(body, stats=stats)
    issues = [
        {
            "severity": i.severity,
            "step_id": i.step_id,
            "rule_id": i.rule_id,
            "message": i.message,
            "suggestion": i.suggestion,
        }
        for i in report.issues
    ]
    out: dict[str, Any] = {
        "status": "success",
        "passed": report.ok,
        "n_errors": len(report.errors),
        "n_warnings": len(report.warnings),
        "issues": issues,
        "summary": format_science_report(report),
        # 表级诊断：审了几张 workflow 表、忽略了几张非 workflow 表（资源/预算/
        # 进度表）、实际审了几行、有没有跨表冲突的 Step ID
        "workflow_tables_detected": stats.get("workflow_tables_detected", 0),
        "non_workflow_tables_ignored": stats.get("non_workflow_tables_ignored", 0),
        "task_rows_audited": stats.get("task_rows_audited", 0),
        "duplicate_step_ids": stats.get("duplicate_step_ids", []),
    }

    return out


async def _audit_computational_workflow(
    state: State, content: str | None = None, draft_path: str | None = None,
    artifact_id: str | None = None, artifact_version: int | None = None, **_: Any,
) -> dict:
    # Older pending invocations may pass plan_name and auto_save. Neither selects
    # input or confers permission to overwrite a staged or published plan.
    try:
        body, source = resolve_workflow_source(state, content, draft_path, artifact_id, artifact_version)
    except (ValueError, OSError, ProjectWorkspaceError) as exc:
        return {"status": "error", "error": str(exc), "auto_saved": False}
    out = inspect_workflow_science(body)
    out.update(subject=source, auto_saved=False, workflow_blocking=False)
    return out


register_tool(
    ToolDefinition(
        name="audit_computational_workflow",
        internal_only=True,
        description="Read-only workflow diagnosis. Select a draft, inline text or a specific published version.",
        parameters_schema={
            "type": "object",
            "properties": {
                **WORKFLOW_SOURCE_PROPERTIES,
                "plan_name": {"type": "string", "description": "Legacy field; does not select a plan."},
                "auto_save": {"type": "boolean", "default": False, "description": "Legacy field; auditing is read-only."},
            },
        },
        allowed_node_types=["analysis"],
    ),
    _audit_computational_workflow,
)
