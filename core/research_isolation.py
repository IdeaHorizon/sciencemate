"""Keep uncertain effects attached to their original execution in continuous research."""

from __future__ import annotations

from dataclasses import dataclass


def root(state):
    execution = getattr(state, "execution", None)
    while getattr(execution, "parent", None) is not None:
        execution = execution.parent
    return getattr(execution, "owner_state", None) or state


def active(state) -> bool:
    from core.continuous_research import MODE

    facts = getattr(root(state), "hook_state", {})
    return bool(facts.get("continuous_loop") and facts.get("autonomy_mode") == MODE)


# Only host-owned facts may relax the fence. A job name, suggested path, new
# idempotency key or an assertion in a model reply is not evidence of isolation.
_REMOTE = {"remote_exec", "remote_job", "remote_file"}
_DISPATCH = {"run_node", "run_nodes_parallel"}
_FILES = {"write_file", "edit_file"}
_LOCAL = {"run_bash", "execute_python", "save_artifact", "import_artifact", "freeze_artifact"}
# A restricted operation may be re-observed, never resubmitted by this module.
NOTICE = (
    "已隔离结果未确认的原操作。请按原运行和调用编号只读核对作业记录和输出。"
    "续跑时框架会复查原回执。证据不足时用 report_blocker 报告原编号和缺失的证据。"
    "原记录未变化时不要重复尝试、改名重投、覆盖相关文件或把未知结果当证据。"
    "可以继续不依赖该操作的调研和计算。"
)


def _normal(path):
    import unicodedata

    return unicodedata.normalize("NFC", str(path.resolve())).casefold()


def _path(state, name):
    from core.project_workspace import resolve_tool_path

    if not isinstance(name, str) or not name:
        return None
    try:
        path = resolve_tool_path(state, name, write=True, root_file=True)
        if path.exists() and path.stat().st_nlink > 1:
            return None
        return _normal(path)
    except (OSError, RuntimeError, ValueError):
        return None


def _scope(state, name, args):
    """An arbitrary command can affect the whole account or local workspace."""
    if name in _REMOTE or name == "submit_job":
        resource = args.get("resource_id")
        if name == "remote_file" and args.get("action") != "upload":
            return {}  # remote source and local destination both matter
        if isinstance(resource, str) and resource.strip():
            return {"resource": resource.strip().casefold()}
        if name == "submit_job" and args.get("scheduler") in {"slurm", "pbs", "lsf"}:
            return {"external_scheduler": True}
    if name in _FILES:
        return {"workspace": [_path(state, args.get("path"))]}
    if name in _LOCAL:
        from core import sandbox
        from core.execution_target import current

        if current().kind != "ssh":
            if name in {"run_bash", "execute_python"} and args.get("workspace") is None:
                try:
                    # Command text and cwd do not constrain writes. Use the
                    # runtime's actual writable roots, including private scratch.
                    roots = sandbox.model_tool_wall(state).writable_roots
                    if roots:
                        return {"workspace": [_normal(path) for path in roots]}
                except (ValueError, OSError, RuntimeError):
                    pass
            return {"workspace": None}
    return {}  # no trusted scope, keep all potentially overlapping writes fenced


def _child_scopes(state, record):
    """Follow only the actual bound child. The node type cannot prove a resource."""
    import json
    from pathlib import Path

    run_id = record.get("child_run_id")
    if not run_id or Path(run_id).name != run_id or run_id in (".", ".."):
        return [{}]
    try:
        saved = json.loads((state.root.parent / run_id / "messages_checkpoint.json").read_text())
        if (
            saved.get("run_id") == run_id
            and saved.get("project_id") == state.project_id
            and saved.get("session_id") == state.session_id
            and saved.get("research_holds")
            and all(item.get("parent_dispatch_id") == record.get("dispatch_id")
                    for item in saved["research_holds"].values())
        ):
            return [
                scope for held in saved["research_holds"].values() for scope in held["scopes"]
            ] or [{}]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return [{}]


def remember(state, call):
    """Pin the exact invocation independently of context eviction and provider ID reuse."""
    import copy

    from core.naming import canonical_tool_name
    from core.tool_call_recovery import parse_tool_arguments

    call_id = call["id"]
    fn = call["function"]
    name = canonical_tool_name(fn["name"])
    state.hook_state.setdefault("_unconfirmed_tool_calls", {})[call_id] = name
    holds = getattr(state, "_research_holds", None)
    if holds is None:
        holds = state._research_holds = {}
    if call_id in holds:
        return
    try:
        args = parse_tool_arguments(fn.get("arguments"))
    except ValueError:
        args = {}
    dispatch_ids = []
    scopes = [_scope(state, name, args)]
    if name in _DISPATCH:
        dispatches = getattr(state, "_child_dispatches", {})
        dispatch_ids = [k for k, r in dispatches.items() if r.get("call_id") == call_id]
        records = [dispatches[k] for k in dispatch_ids if not dispatches[k].get("finished")]
        scopes = [s for record in records for s in _child_scopes(state, record)] or [{}]
    holds[call_id] = dict(call=copy.deepcopy(call), scopes=scopes, dispatch_ids=dispatch_ids,
                          parent_dispatch_id=getattr(state, "parent_dispatch_id", None))
    state.append_transcript("research_action_isolated", tool_call_id=call_id, name=name)


def release(state, call_id):
    if getattr(state, "_research_holds", {}).pop(call_id, None) is not None:
        state.hook_state.get("_unconfirmed_tool_calls", {}).pop(call_id, None)
        state.append_transcript("research_action_reconciled", tool_call_id=call_id)


def held_names(state):
    return {
        key: item["call"]["function"]["name"]
        for key, item in getattr(state, "_research_holds", {}).items()
    }


def _owners(state):
    # Include a live sibling between the child's own checkpoint and handback.
    seen = set()
    pending = [state, root(state)]
    while pending:
        owner = pending.pop()
        if owner is None or id(owner) in seen:
            continue
        seen.add(id(owner))
        yield owner
        execution = getattr(owner, "execution", None)
        pending.extend(child.owner_state for child in getattr(execution, "children", ()))


def restored_dispatch(state, saved, messages):
    """Only a settled, identity-matched child checkpoint proves a safe handoff."""
    from core.conversation_store import unresolved_tool_calls

    dispatch = saved.get("settled_parent_dispatch_id")
    if not dispatch or dispatch != state.parent_dispatch_id or not messages:
        return None
    identity = ("run_id", "node_type", "tenant_id", "project_id", "session_id")
    if any(saved.get(k) != getattr(state, k) for k in identity):
        return None
    pending = ("tool_dispatch", "tool_dispatches", "child_dispatches", "research_holds")
    if any(saved.get(k) for k in pending) or state.hook_state.get("_unconfirmed_tool_calls"):
        return None
    return None if unresolved_tool_calls(messages) else dispatch


def _own_recovery(state, owner, key, held):
    """A synchronous parent waiting for this exact child is not a competing writer."""
    dispatch = getattr(state, "_restored_dispatch", None)
    if not dispatch or getattr(owner, "_recovering_child_call", None) != key:
        return False
    if (state.execution.parent is not owner.execution or state.execution.owner_state is not state
            or getattr(state, "parent_run_id", None) != owner.run_id
            or any(getattr(state, k) != getattr(owner, k)
                   for k in ("tenant_id", "project_id", "session_id"))):
        return False
    if (dispatch != state.parent_dispatch_id or held.get("dispatch_ids") != [dispatch]
            or held["scopes"] != [{}] or held["call"].get("id") != key
            or held["call"]["function"]["name"] != "run_node"):
        return False
    record = getattr(owner, "_child_dispatches", {}).get(dispatch) or {}
    return (record.get("dispatch_id") == dispatch and record.get("call_id") == key
            and record.get("child_run_id") == state.run_id
            and record.get("node_type") == state.node_type
            and record.get("owner_tool") == "run_node" and record.get("slot") is None
            and not record.get("background")
            and not record.get("unconfirmed") and not record.get("finished"))


@dataclass(frozen=True)
class _Restriction:
    """Keep provenance attached to the scopes used for the actual decision."""

    owner: object
    call_id: str
    tool: str
    scopes: list[dict]
    dispatch_id: str | None = None

    def describe(self):
        from core.tool_registry import get_tool

        definition = get_tool(self.tool)
        recovery = "receipt_only"
        if definition and callable(definition.interrupted_recovery):
            recovery = "adapter"
        elif definition and definition.replayable_read is True:
            recovery = "replayable_read"
        # Never expose arguments, paths, remote hosts or the owner's private state.
        return {
            "run_id": getattr(self.owner, "run_id", None),
            "node_type": getattr(self.owner, "node_type", None),
            "tool_call_id": self.call_id,
            "tool_name": self.tool,
            "recovery": recovery,
            **({"dispatch_id": self.dispatch_id} if self.dispatch_id else {}),
        }


def _restrictions(state, *, dispatching=False):
    for owner in _owners(state):
        holds = getattr(owner, "_research_holds", {})
        for key, item in holds.items():
            # Keep the parent's receipt pending, including for siblings and
            # duplicate dispatch checks. Only its bound continuation can work.
            if not dispatching and _own_recovery(state, owner, key, item):
                continue
            yield _Restriction(owner, key, item["call"]["function"]["name"], item["scopes"])
        records = getattr(owner, "_child_dispatches", {})
        pending = owner.hook_state.get("_unconfirmed_tool_calls") or {}
        for key, tool in pending.items():
            if key in holds:
                continue
            if key.startswith("background:") and (record := records.get(key.partition(":")[2])):
                yield _Restriction(
                    owner, record.get("call_id") or key, record.get("owner_tool") or tool,
                    _child_scopes(owner, record), key.partition(":")[2],
                )
            else:
                yield _Restriction(owner, key, tool, [{}])


def _dispatch_conflicts(state, jobs, restrictions):
    if not isinstance(jobs, list) or any(
        not isinstance(job, dict) or job.get("resume_run_id") not in (None, "", "fresh")
        for job in jobs
    ):
        return restrictions
    conflicts = []
    for owner in _owners(state):
        pending = owner.hook_state.get("_unconfirmed_tool_calls") or {}
        for key, record in getattr(owner, "_child_dispatches", {}).items():
            call_id = record.get("call_id")
            if not (
                record.get("unconfirmed") or call_id in pending or "background:" + key in pending
            ):
                continue
            execution = record.get("execution") or {}
            if any(
                record.get("node_type") == job.get("node_type")
                and (
                    job.get("task_id") and job["task_id"] == record.get("task_id")
                    or (job.get("node_inputs") or {}) == (execution.get("node_inputs") or {})
                )
                for job in jobs
            ):
                conflicts.append(_Restriction(
                    owner, call_id or "background:" + key,
                    record.get("owner_tool") or pending.get(call_id) or "run_node", [{}], key,
                ))
    return conflicts


def _overlaps(scope, candidate, hosts):
    if not scope or not candidate:
        return True
    if ("external_scheduler" in scope or "external_scheduler" in candidate) and (
        "workspace" not in candidate or "external_scheduler" in candidate
    ):
        return True
    if "resource" in scope:
        source, target = scope["resource"], candidate.get("resource")
        if source == target:
            return True
        if hosts is not None:
            # Different names cannot establish isolation without verified host identities.
            return (not hosts.get(target) or not hosts.get(source)
                    or not hosts[source].isdisjoint(hosts[target]))
    if "workspace" in scope and "workspace" in candidate:
        left, right = scope["workspace"], candidate["workspace"]
        if not left or not right or not all(left) or not all(right):
            return True
        from pathlib import Path

        return any(Path(a).is_relative_to(b) or Path(b).is_relative_to(a)
                   for a in left for b in right)
    return False


def blocking_calls(state, name, args, *, hosts=None):
    """Additional restrictions only. Ordinary grant, sandbox and budget checks still run."""
    from core.tool_registry import is_read_only

    if not active(state):
        pending = getattr(state, "hook_state", {}).get("_unconfirmed_tool_calls")
        if not pending or is_read_only(name, args):
            return []
        return [_Restriction(state, key, tool, [{}]) for key, tool in pending.items()]
    if is_read_only(name, args):
        return []
    # report_blocker only records the current run's problem for its parent.
    if name in {"web_search", "web_fetch", "write_scratchpad", "consult_other_model",
                "report_blocker"}:
        return []
    if name == "runtime_control" and args.get("action") in {
        "observe_later",
        "research_blocked",
        "resolve_research",
    }:
        return []
    restrictions = list(_restrictions(state, dispatching=name in _DISPATCH))
    if not restrictions:
        return []
    if name in _DISPATCH:
        jobs = args.get("jobs") if name == "run_nodes_parallel" else [args]
        return _dispatch_conflicts(state, jobs, restrictions)
    if name in {"run_bash", "execute_python"} and not any(
        key in args for key in ("workspace", "requirements", "managed")
    ):
        from core import sandbox
        from core.execution_target import current

        if current().is_local and sandbox.shell_is_read_only(state):
            # This process can only write private, ephemeral scratch.
            return []
    candidate = _scope(state, name, args)
    return [
        item for item in restrictions
        if any(_overlaps(scope, candidate, hosts) for scope in item.scopes)
    ]


def blocked(state, name, args):
    return bool(blocking_calls(state, name, args))


async def remote_hosts(state, name, args):
    """Fetch alias evidence only. Re-evaluate live restrictions after this await."""
    if name not in _REMOTE and name != "submit_job":
        return None
    from core.tool_registry import is_read_only

    if not active(state) or is_read_only(name, args):
        return None
    if not any("resource" in scope for item in _restrictions(state) for scope in item.scopes):
        return None
    import asyncio

    from core.remote_resources import call

    try:
        async with asyncio.timeout(5):
            listing = await call(state, "list")
        if listing.get("status") != "success":
            return {}
        hosts = {}
        for row in listing.get("resources", ()):
            if row.get("provider") != "ssh" or str(row.get("project_id")) != str(state.project_id):
                continue
            config = row.get("config") or {}
            host = (config.get("ssh") or {}).get("host")
            observed = (config.get("observation") or {}).get("hostname")
            if host and observed:
                hosts[row["id"].casefold()] = {v.casefold().rstrip(".") for v in (host, observed)}
        return hosts
    except (TimeoutError, TypeError, AttributeError, KeyError):
        return {}


def restore_pending(state, messages, *, turn):
    """If compaction evicted a held exchange, recover its intent before reconciliation."""
    if not getattr(state, "_research_holds", None):
        return
    from core.conversation_store import (
        _place_tool_receipt,
        render_context_change,
        unresolved_tool_calls,
    )
    from core.llm import LLMMessage

    missing = held_names(state).keys() - unresolved_tool_calls(messages).keys()
    if not missing:
        return
    updated = list(messages)
    for key in sorted(missing):
        call = state._research_holds[key]["call"]
        if not any(c.get("id") == key for msg in updated for c in msg.tool_calls or ()):
            updated.append(LLMMessage(role="assistant", content=None, tool_calls=[call]))
        _place_tool_receipt(
            updated,
            LLMMessage(
                role="tool",
                name=call["function"]["name"],
                tool_call_id=key,
                content='{"status":"deferred","outcome":"unknown","do_not_resubmit":true}',
            ),
        )
    render_context_change(state, messages, updated, turn=turn, source="isolated_operation_restored")


def track_pending(state, messages):
    from core.conversation_store import unresolved_tool_calls

    pending = unresolved_tool_calls(messages)
    for key in held_names(state).keys() - pending.keys():
        release(state, key)
    remaining = set(pending)
    for message in reversed(messages):
        if not remaining:
            return
        for call in message.tool_calls or ():
            if call.get("id") in remaining:
                remember(state, call)
                remaining.discard(call["id"])
