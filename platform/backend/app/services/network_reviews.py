"""Project unanswered egress blockers into the existing Continue action.

No permission is held by the App. Only the dispatcher can offer and settle a
fresh operation. The event ID selects evidence, never a host supplied by a client.
"""

from __future__ import annotations

import re

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.models.execution import (
    ASSERTS_ACTIVE_WORK,
    TERMINAL_RUN_STATUSES,
    ExecutionEvent,
    Run,
    RunStatus,
)
from app.services.user_interface import language_for, say


def unanswered(raw):
    """Only framework-originated automatic refusals have an operation to reconsider."""
    if not (
        raw.get("reported_by") == "framework:capability_grants"
        and raw.get("category") == "permission"
        and raw.get("retryable_after_change") is True
        and raw.get("kind") == "capability_not_granted"
        and raw.get("capability") == "egress_host"
        and raw.get("scope") in ("run", "descendants")
        and re.fullmatch(r"[0-9a-f]{64}", str(raw.get("operation_id") or ""))
        and re.fullmatch(r"[a-z0-9][a-z0-9.\-]{0,252}", str(raw.get("subject") or ""))
        and re.fullmatch(r"[a-zA-Z0-9_\-]{1,100}", str(raw.get("reporting_node") or ""))
        and re.fullmatch(r"[a-zA-Z0-9_.:@\-]{1,256}", str(raw.get("blocker_id") or ""))
        and raw.get("denied_run_id")
        and raw.get("execution_target")
    ):
        return {}
    return {
        "networkRequest": {
            "operationId": raw["operation_id"],
            "host": raw["subject"],
            "scope": raw["scope"],
            "sourceRun": raw["denied_run_id"],
            "target": raw["execution_target"],
            "node": raw["reporting_node"],
            "blockerId": raw["blocker_id"],
            "reason": str(raw.get("reason") or "")[:2000],
            "whatFor": str(raw.get("what_for") or "")[:1000],
            "redirectOf": raw.get("redirect_of") or "",
            "taskId": raw.get("task_instance_uuid"),
            "contract": raw.get("task_contract_digest"),
        }
    }


def prompt(item, lang):
    # User text includes only the structured reference. Model-authored prose
    # (purpose and filenames) is shown as evidence and never as user directives.
    return say(
        {
            "zh": "复核上次运行受阻的取件步骤 {step}（{node}，{host}，范围 {scope}）。"
            "先只读核对已有产物和在途作业。只在仍缺材料时，按原任务和用途由原节点重新调用 "
            "request_network_access 等我确认。未批准或已有材料就不要重试。"
            "只接续这一处缺口一次，分别报告授权决定和取件回执。",
            "en": "Review the blocked retrieval {step} ({node}, {host}, scope {scope}). "
            "Check results and in-flight jobs first. Only if the material is still missing, "
            "have the same node call request_network_access for the original task and purpose and "
            "wait for me. If denied or already satisfied, do not retry. Continue only this step "
            "once and report the decision separately from the retrieval receipt.",
        },
        lang,
        step=item["blockerId"],
        node=item["node"],
        host=item["host"],
        scope=item["scope"],
    )


async def candidates(db, session, run):
    if (
        not run
        or run.status == RunStatus.CANCELLED
        or (run.summary or {}).get("interruptionRequestedAt")
        or run.parent_run_id
        or run.session_id != session.session_id
        or run.project_id != session.project_id
        or run.tenant_id != session.tenant_id
    ):
        return []
    snapshot = session.platform_context_snapshot or {}
    if snapshot.get("automaticWorkspace"):
        origin = ((run.summary or {}).get("researchWorkspace") or {}).get("id")
        if not origin or origin != (snapshot.get("researchWorkspace") or {}).get("id"):
            return []
    events = await db.execute(
        select(ExecutionEvent.id, ExecutionEvent.kind, ExecutionEvent.payload, Run.status)
        .join(Run, Run.id == ExecutionEvent.run_id)
        .where(
            ExecutionEvent.session_id == session.session_id,
            ExecutionEvent.project_id == session.project_id,
            ExecutionEvent.workspace_id == session.workspace_id,
            ExecutionEvent.tenant_id == session.tenant_id,
            or_(Run.id == run.id, Run.parent_run_id == run.id),
            ExecutionEvent.kind.in_(
                ("run.blocked", "network.decided", "resource.acquired", "artifact.created")
            ),
        )
        .order_by(ExecutionEvent.sequence)
    )
    requests, decided, obtained = {}, set(), set()
    for event_id, kind, payload, status in events:
        if kind in ("resource.acquired", "artifact.created"):
            obtained.update(
                payload.get(field) for field in ("url", "destination", "name") if payload.get(field)
            )
            if destination := payload.get("destination"):
                obtained.add(destination.replace("\\", "/").rsplit("/", 1)[-1])
            continue
        item = payload.get("networkRequest") if kind == "run.blocked" else payload
        if not item:
            continue
        scope = tuple(item.get(field) for field in ("host", "scope", "node", "target"))
        if kind == "network.decided":
            decided.add(scope)
        elif status != RunStatus.CANCELLED:
            key = (
                *scope,
                item.get("taskId"),
                item.get("contract"),
                item["redirectOf"],
                item["whatFor"],
            )
            requests.setdefault(
                key,
                {
                    **item,
                    "eventId": event_id,
                    "ready": status in TERMINAL_RUN_STATUSES
                    and run.status in TERMINAL_RUN_STATUSES | ASSERTS_ACTIVE_WORK,
                },
            )
    return [
        item
        for key, item in requests.items()
        if key[:4] not in decided and item["whatFor"] not in obtained
    ]


async def require_pending(db, session, run, user, target, text, *, enqueue=False):
    if (
        target.mode == "continue"
        and run
        and target.run_id == run.id
        and (enqueue or run.status in TERMINAL_RUN_STATUSES)
    ):
        for item in await candidates(db, session, run):
            if (
                item["eventId"] == target.review_event_id
                and item["ready"]
                and text == prompt(item, language_for(user))
            ):
                return item
    raise HTTPException(
        409, "The network request is no longer current. Check the original step again."
    )
