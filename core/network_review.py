"""Reconsider one missing network permission in a new, user-requested turn.

A review only routes a fresh permission question to the user. It cannot carry
an answer, resurrect an old operation or replay a retrieval. The turn owner
shares one durable reservation among all children. Decisions and effects
continue to belong exclusively to the normal operation approval ledger.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from shared.lib import filelock
from shared.lib.filesystem import io_path


def identity(state) -> dict:
    from core.execution_target import current

    return {
        "project": state.project_id,
        "session": state.session_id,
        "tenant": state.tenant_id,
        "principal": state.hook_state.get("approval_principal"),
        "attempt": state.platform_attempt_id,
        "target": current().spec,
    }


def pending(state, review) -> bool:
    """Recheck facts with stable identities. Free-text purposes are not paths."""
    from core import jobs, workspace_runtime
    from core.tasks import TaskList, task_directory

    task_id = review.get("taskId")
    if task_id:
        task = TaskList(task_directory(state)).get(task_id)
        if (
            not task
            or task.task_instance_uuid != task_id
            or task.status not in {"pending", "blocked", "in_progress"}
        ):
            return False
        if task.started_in_session_id and task.started_in_session_id != state.session_id:
            return False
    runtime = workspace_runtime.identity(state).get("project_runtime_path") or state.project_root
    if runtime:
        for job in jobs.observe(runtime, only_open=True):
            if job.run_id == review["sourceRun"]:
                return False
    return True


def bind(state, review):
    """Only a new App turn can request a handoff. Never trust tool arguments."""
    state.hook_state.pop("_network_review", None)
    if not review:
        return
    binding = identity(state)
    if (
        not all(binding[k] for k in ("principal", "attempt", "project", "session"))
        or review.get("target") != binding["target"]
        or not pending(state, review)
    ):
        raise ValueError(
            "The original step or execution environment changed. Check its results and jobs."
        )
    state.hook_state["_network_review"] = {"request": review, "identity": binding}


def claim(state, operation, metadata, operation_id):
    """None for an ordinary operation, False for a duplicate, otherwise the reservation."""
    if (
        operation["tool"] != "request_network_access"
        or metadata.get("capability") != "network_egress"
    ):
        return None
    from core.research_isolation import root

    owner = root(state)
    plan = owner.hook_state.get("_network_review")
    if not plan:
        return None
    review = plan["request"]
    if (
        plan["identity"] != identity(state)
        or state.node_type != review["node"]
        or metadata["host"] != review["host"]
        or metadata["scope"] != review["scope"]
        or (metadata.get("redirect_of") or "") != review["redirectOf"]
        or (review.get("whatFor") and metadata.get("what_for") != review["whatFor"])
        or (review.get("taskId") and state.task_instance_uuid != review["taskId"])
        or (review.get("contract") and state.task_contract_digest != review["contract"])
    ):
        return None
    from core.conversation_store import write_snapshot

    # A different child or a restarted dispatcher must not offer the same
    # review a second time. Store no credential or grant in this index.
    key = hashlib.sha256(review["eventId"].encode()).hexdigest()
    path = io_path(Path(owner.root) / "approvals" / ("review-" + key))
    path.parent.mkdir(parents=True, exist_ok=True)
    with filelock.exclusive(path.with_suffix(".lock")):
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")).get("operation_id") != operation_id:
                return False
        elif not pending(state, review):
            return False
        else:
            write_snapshot(path, {"operation_id": operation_id})
    return plan
