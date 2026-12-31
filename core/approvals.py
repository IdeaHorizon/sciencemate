"""Operation approval, owned by the tool dispatcher rather than the model.

Each original tool call owns one locked, atomically replaced record under its
existing run directory. Core owns the mutable phase and immutable invocation;
consumers are the dispatcher, checkpoint recovery and UI projection. Records
share run retention and may only be removed with that run. Legacy pause import
is read-only (0.5.15/0.5.16); retire it when these checkpoints leave the supported
upgrade window. Old highrisk_passes files are inert and never imported.
Messages and UI events are projections of that record.
An approval never authorizes a later model call, another run or another target.
Only the dispatcher can claim the frozen invocation; an interrupted claim needs
the tool owner's receipt recovery, never an automatic second submission.
"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

from core.decision_offer import PAUSE_OFFER_KEY, Answer, Choice, Offer, resolve_answer
from core.tool_call_recovery import parse_tool_arguments
from shared.lib import filelock
from shared.lib.filesystem import io_path

TTL_SECONDS = 3600
PERMISSION_TYPES = frozenset({"highrisk_confirm", "permission", "capability_grant"})
REUSABLE_SCOPE_KINDS = frozenset({"external_job_submit", "cancel_job", "capability_grant"})
_SESSION_GRANTS_KEY = "session_approval_grants"
_invocation = ContextVar("approval_invocation", default=None)
_depth = ContextVar("approval_invocation_depth", default=0)
_claim = ContextVar("approval_execution_claim", default=None)
_physical_unknown = ContextVar("invocation_physical_unknown", default=None)


class ApprovalError(RuntimeError):
    code = "approval_conflict"


class ApprovalExpired(ApprovalError):
    code = "approval_expired"


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def invocation_arguments_digest(arguments):
    """Use the same canonical arguments for process receipts and dispatch recovery."""
    return _digest(arguments)


def _operation(state, tool, arguments, call_id):
    from core.execution_target import current

    return {
        "run_id": state.run_id,
        "session_id": getattr(state, "session_id", None),
        "project_id": getattr(state, "project_id", None),
        "tenant_id": getattr(state, "tenant_id", None),
        "principal": getattr(state, "hook_state", {}).get("approval_principal"),
        "platform_attempt_id": getattr(state, "platform_attempt_id", None),
        "node_type": state.node_type,
        "tool_call_id": call_id,
        "tool": tool,
        "arguments": json.loads(_json(arguments)),
        "execution_target": current().spec,
        "workdir": str(getattr(state, "project_workdir", None) or state.root),
    }


def _same_operation(left, right):
    return {k: v for k, v in left.items() if k != "dispatch_anchor"} == {
        k: v for k, v in right.items() if k != "dispatch_anchor"
    }


def current_operation(state):
    """Read the dispatcher's current invocation without exposing mutable state.

    Composite tools may checkpoint their prepared payload under this identity.
    Approval, claiming and recovery remain owned by this module.
    """
    operation = _invocation.get()
    if not operation or operation.get("run_id") != getattr(state, "run_id", None):
        return None
    return json.loads(_json(operation))


def current_physical_unknown(state):
    """The original invocation's actual unsettled process scope, if any.

    This transient projection is not an authorization or a second effect
    registry. The runtime's process_tree_settlement event and normal operation
    result/checkpoint own its persistent facts.
    """
    operation = _invocation.get()
    holder = _physical_unknown.get()
    if (not operation or not holder or operation.get("run_id") != getattr(state, "run_id", None)
            or holder["run_id"] != operation["run_id"] or holder["receipt"] is None):
        return None
    return json.loads(_json(holder["receipt"]))


def record_physical_unknown(state, receipt):
    """Called only by the subprocess primitive after real cleanup uncertainty."""
    operation = _invocation.get()
    holder = _physical_unknown.get()
    if (not operation or not holder or operation.get("run_id") != getattr(state, "run_id", None)
            or not isinstance(receipt, dict) or receipt.get("cleanup_confirmed") is not False):
        return
    owner = receipt.get("owner") or {}
    if (owner.get("run_id") != operation["run_id"]
            or owner.get("dispatch_anchor") != operation.get("dispatch_anchor")):
        return
    if holder["receipt"] is None:
        holder["receipt"] = json.loads(_json(receipt))


@contextmanager
def invocation(state, tool, arguments, *, call_id=None):
    outer = _invocation.get()
    if outer and outer["run_id"] == getattr(state, "run_id", None):
        nested = _depth.set(_depth.get() + 1)
        try:
            yield outer
        finally:
            _depth.reset(nested)
        return
    call_id = call_id or getattr(state, "hook_state", {}).get(
        "_current_tool_call_id_being_executed"
    )
    # Internal calls have no model call ID. They still get an operation identity,
    # carried by the resulting pause instead of a reusable command credential.
    # Pure helpers and schema refusals accept a smaller state protocol. They
    # need no approval record. A permission result still requires the complete
    # persistent run identity, checked at capture before any answer is offered.
    operation = None
    if all(getattr(state, key, None) for key in ("run_id", "root", "node_type")):
        operation = _operation(state, tool, arguments, call_id or f"internal-{uuid4().hex}")
        claim = _claim.get()
        operation["dispatch_anchor"] = (
            claim["operation"]["dispatch_anchor"]
            if claim and _same_operation(operation, claim["operation"])
            else getattr(state, "_tool_dispatches", {}).get(call_id) or uuid4().hex
        )
    token = _invocation.set(operation)
    physical = _physical_unknown.set({"run_id": getattr(state, "run_id", None), "receipt": None})
    depth = _depth.set(1)
    try:
        yield operation
    finally:
        _depth.reset(depth)
        _physical_unknown.reset(physical)
        _invocation.reset(token)


def _path(state, operation_id):
    if len(operation_id) != 64 or any(c not in "0123456789abcdef" for c in operation_id):
        raise ApprovalError("Invalid approval operation identity")
    return io_path(Path(state.root) / "approvals" / f"{operation_id}.json")


@contextmanager
def _record(state, operation_id):
    path = _path(state, operation_id)
    with filelock.exclusive(path.with_suffix(".lock")):
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if value is not None and (
            value.get("operation_id") != operation_id
            or _digest(value.get("operation")) != operation_id
        ):
            raise ApprovalError("Frozen approval record could not be restored exactly")
        if value is not None and value.get("schema_version") != 1:
            raise ApprovalError("Unsupported approval record version")
        yield value, path


def _write(path, value):
    from core.conversation_store import write_snapshot

    write_snapshot(path, value)


def _is_permission(result):
    return (
        isinstance(result, dict)
        and result.get("status") == "pause"
        and (result.get("pause_event", {}).get("metadata") or {}).get("type") in PERMISSION_TYPES
        and not result.get("child_run_id")
    )


def _challenge(payload):
    meta = payload.get("metadata") or {}
    key = meta.get("authorization_key")
    if meta.get("type") == "capability_grant":
        capability = {k: meta.get(k) for k in ("capability", "host", "gpus")}
        if meta.get("execution_target") is not None:
            capability["execution_target"] = meta["execution_target"]
        # Keep old run-only decisions valid within their original scope.
        if meta.get("scope", "run") != "run":
            capability["scope"] = meta["scope"]
        key = _json(capability)
    if not isinstance(key, str) or not key:
        raise ApprovalError("Permission request has no operation authorization boundary")
    return _digest(key)


def _normalize_reusable_scope(payload):
    """Extract a strictly typed, non-wildcard reusable scope from a permission payload.

    Returns None when the operation is strictly one-shot and may never produce a
    session-scoped grant.
    """
    meta = (payload or {}).get("metadata") or {}
    if meta.get("type") == "capability_grant":
        capability = str(meta.get("capability") or "").strip()
        if capability == "gpu_runtime":
            target = str(meta.get("execution_target") or "local").strip()
            gpus = max(1, int(meta.get("gpus") or 1))
            return {
                "kind": "capability_grant",
                "capability": "gpu_runtime",
                "execution_target": target,
                "max_gpus": gpus,
            }
        host = str(meta.get("host") or "").strip().lower().rstrip(".")
        if host and "*" not in host:
            return {
                "kind": "capability_grant",
                "capability": "egress_host",
                "host": host,
            }
        return None
    raw = meta.get("reusable_scope")
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip()
    if kind not in {"external_job_submit", "cancel_job"}:
        return None
    scheduler = str(raw.get("scheduler") or "").strip().lower()
    target = str(raw.get("target") or "").strip()
    if not scheduler or not target or "*" in scheduler or "*" in target:
        return None
    return {
        "kind": kind,
        "scheduler": scheduler,
        "target": target,
    }


def _scope_label(scope: dict) -> str:
    kind = scope.get("kind")
    if kind == "external_job_submit":
        return f"本会话同类提交均允许（{scope['scheduler']} @ {scope['target']}）"
    if kind == "cancel_job":
        return f"本会话同类取消均允许（{scope['scheduler']} @ {scope['target']}）"
    if kind == "capability_grant" and scope.get("capability") == "gpu_runtime":
        return f"本会话内允许 ≤{scope['max_gpus']} 张 GPU（{scope['execution_target']}）"
    if kind == "capability_grant" and scope.get("capability") == "egress_host":
        return f"本会话及子运行均允许连接 {scope['host']}"
    return "本会话同类范围均允许"


def _scope_summary(scope: dict) -> str:
    kind = scope.get("kind")
    if kind in {"external_job_submit", "cancel_job"}:
        return f"{kind}(scheduler={scope['scheduler']}, target={scope['target']})"
    if kind == "capability_grant" and scope.get("capability") == "gpu_runtime":
        return f"gpu_runtime(target={scope['execution_target']}, max_gpus={scope['max_gpus']})"
    if kind == "capability_grant" and scope.get("capability") == "egress_host":
        return f"egress_host(host={scope['host']})"
    return _json(scope)


def _scope_covers(granted_scope: dict, requested_scope: dict) -> bool:
    if granted_scope.get("kind") != requested_scope.get("kind"):
        return False
    kind = granted_scope.get("kind")
    if kind in {"external_job_submit", "cancel_job"}:
        return (
            granted_scope.get("scheduler") == requested_scope.get("scheduler")
            and granted_scope.get("target") == requested_scope.get("target")
        )
    if kind == "capability_grant":
        if granted_scope.get("capability") != requested_scope.get("capability"):
            return False
        if granted_scope.get("capability") == "egress_host":
            return granted_scope.get("host") == requested_scope.get("host")
        if granted_scope.get("capability") == "gpu_runtime":
            return (
                granted_scope.get("execution_target") == requested_scope.get("execution_target")
                and int(requested_scope.get("max_gpus") or 1)
                <= int(granted_scope.get("max_gpus") or 0)
            )
    return False


def session_approval_grants(state) -> list[dict]:
    """Return active narrow session-scoped grants bound to this state's session."""
    hook_state = getattr(state, "hook_state", None)
    if not isinstance(hook_state, dict):
        return []
    raw = hook_state.get(_SESSION_GRANTS_KEY)
    if not isinstance(raw, list):
        return []
    session_id = getattr(state, "session_id", None)
    project_id = getattr(state, "project_id", None)
    valid = []
    for entry in raw:
        if not isinstance(entry, dict) or not isinstance(entry.get("scope"), dict):
            continue
        if session_id and entry.get("session_id") and entry.get("session_id") != session_id:
            continue
        if project_id and entry.get("project_id") and entry.get("project_id") != project_id:
            continue
        valid.append(entry)
    return valid


def match_session_grant(state, scope: dict | None, *, execution_target: str) -> dict | None:
    if not isinstance(scope, dict):
        return None
    for entry in reversed(session_approval_grants(state)):
        if entry.get("execution_target") != execution_target:
            continue
        if _scope_covers(entry["scope"], scope):
            return entry
    return None


def _explain_uncovered_scope(state, scope: dict | None, *, execution_target: str) -> str:
    """Explain clearly why prior session grants did not cover this request (#1498)."""
    if scope is None:
        return "此前授权说明：该操作未声明可复用的会话级范围，每次执行均须单独确认。"
    grants = session_approval_grants(state)
    if not grants:
        return (
            f"此前授权说明：本会话尚未授予 {_scope_summary(scope)} 的范围授权，"
            "因此需要你确认（可仅批准本次，或授权本会话内同类范围自动放行）。"
        )
    same_kind = [g for g in grants if (g.get("scope") or {}).get("kind") == scope.get("kind")]
    if not same_kind:
        prior = "、".join(_scope_summary(g["scope"]) for g in grants[-3:])
        return (
            f"此前授权未覆盖本次操作：本会话已有授权为 [{prior}]，"
            f"不包含本次操作类型 {_scope_summary(scope)}。"
        )
    diffs: list[str] = []
    for g in same_kind[-3:]:
        gs = g["scope"]
        parts: list[str] = []
        if g.get("execution_target") != execution_target:
            parts.append(
                f"执行环境不同（已授 {g.get('execution_target')} vs 本次 {execution_target}）"
            )
        if gs.get("scheduler") != scope.get("scheduler"):
            parts.append(f"调度器不同（已授 {gs.get('scheduler')} vs 本次 {scope.get('scheduler')}）")
        if gs.get("target") != scope.get("target"):
            parts.append(f"目标不同（已授 {gs.get('target')} vs 本次 {scope.get('target')}）")
        if gs.get("capability") != scope.get("capability"):
            parts.append(f"能力不同（已授 {gs.get('capability')} vs 本次 {scope.get('capability')}）")
        if scope.get("capability") == "egress_host" and gs.get("host") != scope.get("host"):
            parts.append(f"主机不同（已授 {gs.get('host')} vs 本次 {scope.get('host')}）")
        if (
            scope.get("capability") == "gpu_runtime"
            and gs.get("capability") == "gpu_runtime"
            and int(scope.get("max_gpus") or 1) > int(gs.get("max_gpus") or 0)
        ):
            parts.append(
                f"GPU 数量超出已授权上限（已授 ≤{gs.get('max_gpus')} 张 vs 本次申请 {scope.get('max_gpus')} 张）"
            )
        if parts:
            diffs.append(f"{_scope_summary(gs)} → " + "；".join(parts))
    detail = " | ".join(diffs) if diffs else "范围边界不匹配"
    return f"此前授权未覆盖本次操作：{detail}。"


def record_session_grant(
    state,
    scope: dict,
    *,
    execution_target: str,
    source_operation_id: str,
    granted_by: str = "person",
) -> dict:
    entry = {
        "scope": json.loads(_json(scope)),
        "execution_target": execution_target,
        "session_id": getattr(state, "session_id", None),
        "project_id": getattr(state, "project_id", None),
        "granted_by_run_id": getattr(state, "run_id", None),
        "source_operation_id": source_operation_id,
        "granted_by": granted_by,
        "granted_at": time.time(),
    }
    _merge_session_grant(state, entry)
    state.append_transcript(
        "session_approval_grant_recorded",
        scope=entry["scope"],
        execution_target=execution_target,
        source_operation_id=source_operation_id,
        granted_by=granted_by,
    )
    # Propagate up to live parent run in the same session so sibling child runs
    # spawned later inherit this explicitly approved session scope immediately.
    parent_run_id = getattr(state, "parent_run_id", None)
    if parent_run_id:
        try:
            from core.executor import get_active_run

            parent_info = get_active_run(parent_run_id)
            if parent_info is not None and getattr(parent_info, "state", None) is not None:
                rollup_session_grants(parent_info.state, state)
        except Exception:
            pass
    return entry


def _merge_session_grant(target_state, entry: dict) -> bool:
    hook_state = getattr(target_state, "hook_state", None)
    if not isinstance(hook_state, dict):
        return False
    target_session = getattr(target_state, "session_id", None)
    target_project = getattr(target_state, "project_id", None)
    if target_session and entry.get("session_id") and entry.get("session_id") != target_session:
        return False
    if target_project and entry.get("project_id") and entry.get("project_id") != target_project:
        return False
    grants = list(hook_state.get(_SESSION_GRANTS_KEY) or [])
    for existing in grants:
        if (
            isinstance(existing, dict)
            and existing.get("execution_target") == entry.get("execution_target")
            and existing.get("scope") == entry.get("scope")
        ):
            return False
    grants.append(json.loads(_json(entry)))
    hook_state[_SESSION_GRANTS_KEY] = grants[-64:]
    return True


def inherit_session_grants(child_state, parent_state) -> list[dict]:
    if parent_state is None:
        return []
    added = []
    for entry in session_approval_grants(parent_state):
        if _merge_session_grant(child_state, entry):
            added.append(entry["scope"])
    if added:
        child_state.append_transcript(
            "session_approval_grants_inherited",
            parent_run_id=getattr(parent_state, "run_id", None),
            scopes=added,
        )
    return added


def rollup_session_grants(parent_state, child_state) -> list[dict]:
    if parent_state is None or child_state is None:
        return []
    added = []
    for entry in session_approval_grants(child_state):
        if _merge_session_grant(parent_state, entry):
            added.append(entry["scope"])
    return added


def _offer(record):
    source = record["question"]
    meta = source.get("metadata") or {}
    capability = meta.get("type") == "capability_grant"
    options = source.get("options") or ["批准执行", "拒绝"]
    operation = record["operation"]
    review = record.get("network_review")
    reusable_scope = None if review else _normalize_reusable_scope(source)
    from core.secrets import redact

    renewal_notice = ""
    if record.get("renewal_reason") == "approval_expired":
        renewal_notice = (
            "上次确认已超时（超过有效期），原操作尚未执行。请重新核对并确认是否继续。\n\n"
        )
    uncovered_reason = (
        f"复核原步骤 {review['request']['blockerId']}。只批准当前申请的范围，取件结果需另行核实。"
        if review else str(record.get("uncovered_reason") or "").strip()
    )
    uncovered_block = f"\n{uncovered_reason}\n" if uncovered_reason else ""
    context = (
        renewal_notice
        + source.get("context", "")
        + uncovered_block
        + "\n\n"
        + f"执行工具：{operation['tool']}\n执行环境：{operation['execution_target']}\n"
        + f"默认工作目录：{operation['workdir']}\n完整调用参数：\n"
        + _json(redact(operation["arguments"]))
    )
    choices: tuple[Choice, ...] = (
        Choice(id="approve", label=options[0]),
        Choice(id="deny", label=options[1]),
    )
    if reusable_scope is not None:
        choices = (
            *choices,
            Choice(
                id="approve_session",
                label=_scope_label(reusable_scope),
                description=f"允许范围：{_scope_summary(reusable_scope)}（仅限当前会话与执行环境，超出范围时仍会单独询问）",
            ),
        )
    offer = Offer(
        decision_id=f"approval:{record['operation_id']}:{record['revision']}",
        kind=meta["type"],
        question=source["question"],
        context=context,
        choices=choices,
        recommended_id="deny" if capability else None,
    ).to_pause_payload()
    extra_meta = {
        "approval_operation_id": record["operation_id"],
    }
    if review:
        extra_meta["network_review_event_id"] = review["request"]["eventId"]
    if reusable_scope is not None:
        extra_meta["reusable_scope"] = reusable_scope
    if uncovered_reason:
        extra_meta["uncovered_reason"] = uncovered_reason
    if record.get("renewal_reason"):
        extra_meta["approval_renewal_reason"] = record["renewal_reason"]
    if record.get("expired_offer_ids"):
        extra_meta["approval_renewed_from_offer_ids"] = list(record["expired_offer_ids"])
    return {
        **source,
        **offer,
        PAUSE_OFFER_KEY: offer,
        "pending_tool_call_id": record["operation"]["tool_call_id"],
        "asking_run_id": record["operation"]["run_id"],
        "asking_node_type": record["operation"]["node_type"],
        "metadata": {**meta, **extra_meta},
    }


def _paused(record):
    return {"status": "pause", "executed": False, "pause_event": _offer(record)}


def _prepare(state, operation, result):
    from core.secrets import redact

    if redact(operation) != operation:
        raise ApprovalError(
            "Secret-bearing arguments cannot be durably approved; use a managed secret reference"
        )
    operation_id = _digest(operation)
    question = result["pause_event"]
    challenge = _challenge(question)
    with _record(state, operation_id) as (record, path):
        if record is None:
            record = {
                "schema_version": 1,
                "operation_id": operation_id,
                "operation": operation,
                "revision": 0,
                "granted": [],
                "created_at": time.time(),
            }
        if record["operation"] != operation:
            raise ApprovalError("Frozen operation identity changed")
        if record.get("phase") in {"completed", "denied"}:
            return record
        claim = _claim.get()
        if record.get("phase") in {"approved", "executing"} and not (
            claim
            and claim["operation_id"] == operation_id
            and record.get("claim") == claim.get("claim")
        ):
            return record  # a duplicate dispatch cannot replace a live decision
        if challenge in record["granted"]:
            raise ApprovalError("Tool requested an already approved boundary again")
        if (
            record.get("challenge") != challenge
            or record.get("phase") != "pending"
            or time.time() >= record.get("expires_at", 0)
        ):
            reusable_scope = _normalize_reusable_scope(question)
            record.update(
                revision=record["revision"] + 1,
                phase="pending",
                challenge=challenge,
                question=question,
                uncovered_reason=_explain_uncovered_scope(
                    state, reusable_scope, execution_target=operation["execution_target"]
                ),
                expires_at=time.time() + TTL_SECONDS,
            )
            record.pop("claim", None)
            _write(path, record)
        return record


def authorized(state, text):
    """Only the currently claimed, exact invocation may pass its approved gate."""
    claim = _claim.get()
    operation = _invocation.get()
    if not claim or not operation or operation != claim["operation"]:
        return False
    if operation["run_id"] != state.run_id:
        return False
    with _record(state, claim["operation_id"]) as (record, _):
        return bool(
            record
            and record.get("phase") == "executing"
            and record.get("claim") == claim["claim"]
            and _digest(text) in record["granted"]
        )


async def capture(state, result):
    """Bind a tool's permission result before it can reach messages or the UI."""
    operation = _invocation.get()
    if _depth.get() != 1:
        return result
    unsettled = current_physical_unknown(state)
    if unsettled is not None:
        # A composite's prose/status cannot overwrite a primitive's physical
        # uncertainty, nor turn it into permission to submit another action.
        result = dict(result) if isinstance(result, dict) else {"wrapper_result": result}
        if result.get("status") != "unknown":
            result["wrapper_status"] = result.get("status")
        if result.get("error"):
            result["wrapper_error"] = result["error"]
        result.update(status="unknown", outcome="unknown", execution_outcome="unconfirmed",
                      returncode=None, do_not_resubmit=True, safe_to_retry=False,
                      process_tree_receipt=unsettled,
                      error="The original operation still owns an unconfirmed process scope.")
    if operation is None:
        if _is_permission(result):
            raise ApprovalError("A permission requires an addressable persistent run")
        return result
    claim = _claim.get()
    own_claim = claim and claim["operation"] == operation
    if _is_permission(result):
        record = _prepare(state, operation, result)
        if record.get("phase") in {"completed", "denied"}:
            return record["result"]
        if record.get("phase") in {"approved", "executing"}:
            return await run_approved(state, record["operation_id"])
        if record.get("network_review"):
            return _paused(record)
        if not own_claim:
            from shared.lib.dangerous_commands import preauthorized

            category = (record["question"].get("metadata") or {}).get("category", "")
            if (
                category
                and preauthorized(category)
                and record["question"]["metadata"].get("type") != "capability_grant"
            ):
                decide(state, _offer(record), "approve", answered_by="policy")
                return await run_approved(state, record["operation_id"])
            reusable_scope = _normalize_reusable_scope(record["question"])
            matched_grant = match_session_grant(
                state,
                reusable_scope,
                execution_target=operation["execution_target"],
            )
            if matched_grant is not None:
                state.append_transcript(
                    "approval_auto_authorized_by_session_grant",
                    operation_id=record["operation_id"],
                    scope=reusable_scope,
                    source_operation_id=matched_grant.get("source_operation_id"),
                )
                decide(state, _offer(record), "approve", answered_by="session_grant")
                return await run_approved(state, record["operation_id"])
            # New operator and session grants always take precedence over an
            # old automatic denial. Returning to assisted mode allows a person
            # to decide again. Rephrasing the reason does not create authority.
            from core import network_review
            from core.capability_grants import prior_egress_denial
            from core.pause_driver import unattended

            review = network_review.claim(
                state, operation, record["question"]["metadata"], record["operation_id"]
            )
            if review is False:
                denied = decide(state, _offer(record), "deny", answered_by="review_unavailable")
                return denied["result"]
            if review:
                with _record(state, record["operation_id"]) as (record, path):
                    if record["phase"] != "pending":
                        return payload_result(record)
                    record["network_review"] = review
                    _write(path, record)
                return _paused(record)
            if unattended() and (prior := prior_egress_denial(state, record["question"]["metadata"])):
                denied = decide(state, _offer(record), "deny", answered_by="auto")
                return {**denied["result"], "blocker_id": prior["blocker_id"],
                        "error": "No new authorization. Use an approved source or return the gap to Analysis."}
        return _paused(record)
    if own_claim:
        with _record(state, claim["operation_id"]) as (record, path):
            if record.get("claim") != claim["claim"] or record.get("phase") != "executing":
                raise ApprovalError("Approval execution ownership changed")
            record.update(phase="completed", result=result, completed_at=time.time())
            _write(path, record)
    return result


def decide(state, payload, choice, *, answered_by="person"):
    operation_id = (payload.get("metadata") or {}).get("approval_operation_id")
    if not operation_id:
        raise ApprovalError("Permission has no frozen operation")
    with _record(state, operation_id) as (record, path):
        if record is None:
            raise ApprovalError("Original operation record is missing")
        operation = record["operation"]
        if not _same_operation(
            operation,
            _operation(state, operation["tool"], operation["arguments"], operation["tool_call_id"]),
        ):
            raise ApprovalError("Approval belongs to a different operation context")
        current = Offer.from_pause_payload(_offer(record))
        supplied = Offer.from_pause_payload(payload)
        if supplied.offer_id != current.offer_id:
            if supplied.offer_id in (record.get("expired_offer_ids") or []):
                raise ApprovalExpired(
                    "This approval expired; inspect the renewed card before approving"
                )
            raise ApprovalError("This approval has been superseded")
        if choice not in {"approve", "approve_session", "deny"}:
            raise ApprovalError("An explicit approve or deny choice is required")
        review = record.get("network_review")
        reusable_scope = None if review else _normalize_reusable_scope(record["question"])
        if review and choice == "approve" and answered_by != "person":
            raise ApprovalError("A network review requires a human decision")
        if choice == "approve_session" and reusable_scope is None:
            raise ApprovalError("Session-scoped approval is not available for this operation")
        if record.get("decision") == choice and record.get("phase") != "pending":
            return record  # idempotent acknowledgement, never another execution
        if record.get("phase") != "pending":
            raise ApprovalError("This operation already has a different decision")
        if choice in {"approve", "approve_session"} and time.time() >= record["expires_at"]:
            raise ApprovalExpired(
                "This approval expired; inspect the operation before requesting a new approval"
            )
        record.update(decision=choice, answered_by=answered_by, decided_at=time.time())
        if choice == "deny":
            record.update(
                phase="denied",
                result={
                    "status": "error",
                    "error_code": "approval_denied",
                    "error": "The operation was denied and was not executed.",
                    "executed": False,
                },
            )
        else:
            record["granted"] = list(dict.fromkeys([*record["granted"], record["challenge"]]))
            record["phase"] = "approved"
        _write(path, record)
    if choice == "approve_session" and reusable_scope is not None:
        record_session_grant(
            state,
            reusable_scope,
            execution_target=record["operation"]["execution_target"],
            source_operation_id=operation_id,
            granted_by=answered_by,
        )
    state.append_transcript(
        "approval_decided",
        operation_id=operation_id,
        choice=choice,
        answered_by=answered_by,
        offer_id=current.offer_id,
    )
    return record


def choice_for(payload, answer):
    """Strict command adapter. Discussion, conditions and negation never approve."""
    offer = Offer.from_pause_payload(payload)
    if isinstance(answer, dict):
        if answer.get("offer_id") != offer.offer_id:
            expired_ids = (payload.get("metadata") or {}).get("approval_renewed_from_offer_ids") or []
            if answer.get("offer_id") in expired_ids:
                raise ApprovalExpired(
                    "This approval expired; inspect the renewed card before approving"
                )
            raise ApprovalError("An approval must address the current offer_id")
        if not str(answer.get("choice_id") or "").strip():
            raise ApprovalError("An approval choice must name an offered action")
        value = resolve_answer(offer, answer)
    else:
        text = str(answer or "").strip().casefold()
        aliases = {
            "批准": "approve",
            "同意": "approve",
            "approve": "approve",
            "yes": "approve",
            "允许": "approve",
            "allow": "approve",
            "grant": "approve",
            "拒绝": "deny",
            "不同意": "deny",
            "deny": "deny",
            "no": "deny",
            "不允许": "deny",
            "approve_session": "approve_session",
            "本会话允许": "approve_session",
            "会话内允许": "approve_session",
        }
        offered_literals = {literal for choice in offer.choices
                            for literal in (choice.id.casefold(), choice.label.strip().casefold())}
        offered_ordinals = {literal for index in range(1, len(offer.choices) + 1)
                            for literal in (str(index), f"[{index}]")}
        if text not in offered_literals and text not in offered_ordinals:
            mapped = aliases.get(text, "")
            if mapped and mapped in {choice.id for choice in offer.choices}:
                text = mapped
            else:
                text = ""
        if not text:
            raise ApprovalError("Choose an exact option or its displayed number. Discussion keeps the request pending.")
        value = resolve_answer(offer, text)
    if not isinstance(value, Answer) or value.choice_id not in {"approve", "approve_session", "deny"}:
        raise ApprovalError("This message discusses the operation; it is not an explicit approval")
    # Notes can add conditions or retract a selection. Do not guess which
    # part is authoritative. A denial with a reason never extends authority.
    if isinstance(answer, dict) and value.choice_id != "deny" and value.note.strip():
        raise ApprovalError("Approval with a note needs separate confirmation")
    return value.choice_id


def load(state, payload):
    operation_id = (payload.get("metadata") or {}).get("approval_operation_id")
    if not operation_id:
        return None
    with _record(state, operation_id) as (record, _):
        if record is None:
            raise ApprovalError("Original approval record is missing")
        return record


def apply_capability_decision(state, record):
    """Materialize an accepted capability decision, never an unaccepted answer."""
    meta = record["question"].get("metadata") or {}
    if meta.get("type") != "capability_grant":
        return None
    from core import capability_grants as grants

    approved = record.get("decision") in {"approve", "approve_session"}
    if approved and meta.get("capability") == grants.GPU_CAPABILITY:
        granted = grants.grant_gpu_from_answer(
            state, int(meta.get("gpus") or 1), "approve", reason=str(meta.get("reason") or ""),
            target=str(meta.get("execution_target") or "local"),
        )
        granted = bool(granted and grants.gpu_lease(state) is not None)
    elif approved:
        from core import network_review

        review = record.get("network_review")
        if review and (review["identity"] != network_review.identity(state)
                       or not network_review.pending(state, review["request"])):
            return {"status": "error", "error_code": "review_superseded", "executed": False,
                    "error": "The execution identity changed or the step is no longer pending."}
        granted = grants.grant_from_answer(
            state, str(meta.get("host") or ""), "approve", reason=str(meta.get("reason") or ""),
            scope="descendants" if record.get("decision") == "approve_session" else meta.get("scope", "run"),
            review_binding=review["identity"] if review else None,
        )
        granted = bool(granted and grants.is_granted(state, str(meta.get("host") or "")))
    else:
        granted = False
        if record.get("answered_by") == "auto":
            reviewable = record["operation"]["tool"] == "request_network_access"
            grants.record_not_granted(
                state, meta, operation_id=record["operation_id"] if reviewable else ""
            )
    state.append_transcript(
        "capability_grant_answered",
        capability=meta.get("capability"),
        host=meta.get("host"),
        scope=meta.get("scope", "run"),
        reporting_node=state.node_type,
        execution_target=record["operation"]["execution_target"],
        granted=granted,
        answer_unreadable=False,
        answered_by=record.get("answered_by", "person"),
        operation_id=record["operation_id"],
    )
    if approved and not granted:
        return {
            "status": "error",
            "error_code": "capability_not_enforceable",
            "executed": False,
            "error": (
                "The approved capability could not be obtained; the operation was not executed."
            ),
        }
    return None


def payload_result(record):
    return record["result"] if record["phase"] in {"completed", "denied"} else _paused(record)


async def run_approved(state, operation_id):
    # The claim receipt survives a process crash; the OS lock tells us whether
    # its executor is still present. Competing answers wait for that same result.
    import asyncio

    lock = _path(state, operation_id).with_suffix(".execution.lock")
    handle = filelock.try_hold(lock)
    while handle is None:
        from core.job_wait import cancellable

        await cancellable(state, asyncio.sleep(0.05))
        handle = filelock.try_hold(lock)
    try:
        while True:
            result = await _run_approved(state, operation_id)
            if not _is_permission(result):
                return result
            meta = result["pause_event"].get("metadata") or {}
            from shared.lib.dangerous_commands import preauthorized

            category = meta.get("category", "")
            if (
                meta.get("type") != "capability_grant"
                and category
                and preauthorized(category)
            ):
                decide(state, result["pause_event"], "approve", answered_by="policy")
                continue
            reusable_scope = _normalize_reusable_scope(result["pause_event"])
            with _record(state, operation_id) as (rec, _):
                op_target = (rec or {}).get("operation", {}).get("execution_target", "")
            matched = match_session_grant(state, reusable_scope, execution_target=op_target)
            if matched is not None:
                state.append_transcript(
                    "approval_auto_authorized_by_session_grant",
                    operation_id=operation_id,
                    scope=reusable_scope,
                    source_operation_id=matched.get("source_operation_id"),
                )
                decide(state, result["pause_event"], "approve", answered_by="session_grant")
                continue
            return result
    finally:
        filelock.release(handle)
        handle.close()


async def _run_approved(state, operation_id):
    from core import tool_registry

    with _record(state, operation_id) as (record, path):
        if record is None:
            raise ApprovalError("Original operation is missing")
        if record["phase"] in {"completed", "denied"}:
            if record["phase"] == "denied":
                apply_capability_decision(state, record)
            return record["result"]
        if record["phase"] == "pending":
            return _paused(record)
        if record["phase"] == "executing":
            interrupted = record
        else:
            interrupted = None
        if record["phase"] not in {"approved", "executing"}:
            raise ApprovalError("Operation is not approved for execution")
        operation = record["operation"]
        if not _same_operation(
            operation,
            _operation(state, operation["tool"], operation["arguments"], operation["tool_call_id"]),
        ):
            raise ApprovalError("Execution target or operation identity changed after approval")
        if not interrupted and time.time() >= record["expires_at"]:
            raise ApprovalExpired("Approval expired before execution was claimed")
        if not interrupted:
            record.update(phase="executing", claim=uuid4().hex, claimed_at=time.time())
            _write(path, record)
    if interrupted:
        # Owner recovery may return an existing receipt. Merely declaring a
        # call replayable is not an execution receipt, and does not reopen a claim.
        import inspect

        owner = tool_registry.get_tool(operation["tool"])
        recovery = (
            owner.interrupted_recovery(
                operation["arguments"], state=state, tool_call_id=operation["tool_call_id"]
            )
            if owner and callable(owner.interrupted_recovery)
            else None
        )
        if inspect.isawaitable(recovery):
            recovery = await recovery
        from core import research_isolation
        if research_isolation.active(state) and not (isinstance(recovery, dict) and "result" in recovery):
            # The approval has already been consumed. Store uncertainty under
            # that claim, allowing only the owner to correct its receipt later.
            recovery = {"result": dict(status="unknown", outcome="unknown", do_not_resubmit=True,
                                       safe_to_retry=False, error_code="unconfirmed_tool_outcome")}
        if isinstance(recovery, dict) and "result" in recovery:
            result = recovery["result"]
            if _is_permission(result):
                token = _claim.set(interrupted)
                try:
                    return _paused(_prepare(state, operation, result))
                finally:
                    _claim.reset(token)
            with _record(state, operation_id) as (saved, path):
                if saved["phase"] == "executing" and saved["claim"] == interrupted["claim"]:
                    saved.update(phase="completed", result=result, completed_at=time.time())
                    _write(path, saved)
                elif saved["phase"] == "completed":
                    result = saved["result"]
                else:
                    raise ApprovalError("Execution owner changed during reconciliation")
            return result
        from core.conversation_store import UnconfirmedToolOutcome

        raise UnconfirmedToolOutcome(
            "Approved operation has no confirmed receipt; reconcile its original execution"
        )
    token = _claim.set(record)
    frame = _invocation.set(None)
    previous = state.hook_state.get("_current_tool_call_id_being_executed")
    state.hook_state["_current_tool_call_id_being_executed"] = operation["tool_call_id"]
    try:
        unavailable = apply_capability_decision(state, record)
        if unavailable:
            with _record(state, operation_id) as (saved, path):
                saved.update(phase="completed", result=unavailable, completed_at=time.time())
                _write(path, saved)
            return unavailable
        return await tool_registry.execute(operation["tool"], state, **operation["arguments"])
    finally:
        state.hook_state["_current_tool_call_id_being_executed"] = previous
        _invocation.reset(frame)
        _claim.reset(token)


async def resume(ctx, answer):
    payload = ctx.pause_event.to_dict()
    operation_id = (payload.get("metadata") or {}).get("approval_operation_id")
    if not operation_id:
        # Read-only legacy migration: import the exact pending call, never old
        # cached passes. A fresh explicit answer still addresses this operation.
        call = next(
            (
                c
                for m in ctx.messages
                for c in m.tool_calls or []
                if c.get("id") == ctx.pending_tool_call_id
            ),
            None,
        )
        if call is None:
            raise ApprovalError("Original permission call is missing")
        function = call["function"]
        arguments = parse_tool_arguments(function.get("arguments"))
        meta = payload.setdefault("metadata", {})
        legacy = ctx.state.hook_state.pop("_highrisk_pending_ask", {})
        if not meta.get("authorization_key"):
            meta["authorization_key"] = legacy.get("text")
        operation = _operation(ctx.state, function["name"], arguments, call["id"])
        operation["dispatch_anchor"] = uuid4().hex
        record = _prepare(ctx.state, operation, {"status": "pause", "pause_event": payload})
        ctx.state.append_transcript(
            "approval_legacy_imported", operation_id=record["operation_id"], tool_call_id=call["id"]
        )
        # Resolve the answer against the question actually shown before migration.
        selected = choice_for(payload, answer)
        payload = _offer(record)
        from core.pause import PauseEvent

        ctx.pause_event = PauseEvent.from_payload(
            payload, pending_tool_call_id=ctx.pending_tool_call_id
        )
    else:
        selected = choice_for(payload, answer)
    try:
        from core.pause_driver import AutomaticAnswer

        decide(
            ctx.state,
            payload,
            selected,
            answered_by="auto" if isinstance(answer, AutomaticAnswer) else "person",
        )
        from core.agent_loop import end_pause
        from core.pause_driver import _settle_relays

        _settle_relays(ctx)
        end_pause(ctx, response_preview=f"Operation {selected}", answer_accepted=True)
        return await run_approved(ctx.state, payload["metadata"]["approval_operation_id"])
    except ApprovalExpired:
        return await renew_expired(ctx.state, payload["metadata"]["approval_operation_id"])


async def renew_expired(state, operation_id):
    import inspect
    from core import tool_registry

    with _record(state, operation_id) as (record, _):
        if record is None:
            raise ApprovalError("Original operation record is missing")
        if record["phase"] not in {"pending", "approved"} or time.time() < record["expires_at"]:
            return payload_result(record)
        operation = json.loads(_json(record["operation"]))
        expired_offer_id = Offer.from_pause_payload(_offer(record)).offer_id

    # Give the owning tool a read-only chance to confirm the target precondition
    # still requires confirmation (e.g. a job scheduled for cancellation may
    # already have finished naturally while waiting for approval).
    tool_def = tool_registry.get_tool(operation["tool"])
    recheck = getattr(tool_def, "expired_approval_recheck", None) if tool_def is not None else None
    if callable(recheck):
        outcome = recheck(operation["arguments"], state=state)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if (
            isinstance(outcome, dict)
            and isinstance(outcome.get("result"), dict)
            and not _is_permission(outcome["result"])
        ):
            settled_result = outcome["result"]
            with _record(state, operation_id) as (record, path):
                if record is None:
                    raise ApprovalError("Original operation record is missing")
                if record["phase"] in {"pending", "approved"}:
                    record.update(
                        phase="completed",
                        result=settled_result,
                        resolved_by="expired_precondition_settled",
                        completed_at=time.time(),
                    )
                    _write(path, record)
                    state.append_transcript(
                        "approval_expired_precondition_settled",
                        operation_id=operation_id,
                        tool=operation["tool"],
                        expired_offer_id=expired_offer_id,
                    )
                return payload_result(record)

    with _record(state, operation_id) as (record, path):
        if record is None:
            raise ApprovalError("Original operation record is missing")
        if record["phase"] in {"pending", "approved"} and time.time() >= record["expires_at"]:
            expired_ids = list(record.get("expired_offer_ids") or [])
            if expired_offer_id and expired_offer_id not in expired_ids:
                expired_ids.append(expired_offer_id)
            record.update(
                phase="pending",
                revision=record["revision"] + 1,
                granted=[],
                expires_at=time.time() + TTL_SECONDS,
                renewal_reason="approval_expired",
                expired_offer_ids=expired_ids,
            )
            record.pop("decision", None)
            _write(path, record)
            state.append_transcript(
                "approval_expired_renewed",
                operation_id=operation_id,
                tool=operation["tool"],
                revision=record["revision"],
                expired_offer_id=expired_offer_id,
            )
        return payload_result(record)


def _find_operation(state, tool_call_id, tool, arguments):
    operation = _operation(state, tool, arguments, tool_call_id)
    candidates = []
    anchor = getattr(state, "_tool_dispatches", {}).get(tool_call_id)
    for path in io_path(Path(state.root) / "approvals").glob("*.json"):
        item = json.loads(path.read_text(encoding="utf-8"))
        if _same_operation(operation, item["operation"]) and (
            not anchor or item["operation"].get("dispatch_anchor") == anchor
        ):
            candidates.append(item["operation_id"])
    if len(candidates) != 1:
        return None
    return candidates[0]


def recover_result(state, tool_call_id, tool, arguments):
    """Return confirmed receipts; unknown outcomes still need their real owner."""
    from core.conversation_store import tool_result_is_unconfirmed

    operation_id = _find_operation(state, tool_call_id, tool, arguments)
    if operation_id is None:
        return None
    with _record(state, operation_id) as (record, _):
        if record["phase"] in {"completed", "denied"}:
            if not tool_result_is_unconfirmed(record["result"]):
                return {"result": record["result"]}
        if record["phase"] == "pending":
            return {"result": _paused(record)}
    return None


def record_recovered_result(state, tool_call_id, tool, arguments, result):
    """An owner may correct an unknown receipt without reopening execution."""
    from core.conversation_store import tool_result_is_unconfirmed

    operation_id = _find_operation(state, tool_call_id, tool, arguments)
    if operation_id is None:
        return
    with _record(state, operation_id) as (record, path):
        if (
            record["phase"] == "completed"
            and tool_result_is_unconfirmed(record["result"])
            and result != record["result"]
        ):
            record.setdefault("superseded_results", []).append(record["result"])
            record.update(result=result, reconciled_at=time.time())
            _write(path, record)
