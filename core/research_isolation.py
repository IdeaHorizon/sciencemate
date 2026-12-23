"""Keep uncertain effects attached to their original execution in continuous research."""

from __future__ import annotations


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
    "已隔离结果未确认的原操作。框架按原编号和执行记录自动复查。"
    "只读核查原作业和输出，不改名重投，不覆盖可能仍在使用的文件，不把未知结果当证据。"
    "立即推进独立的文献调研、解析推导、对照检验或其他资源上的计算，另存独立结果。"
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


def _restrictions(state):
    for owner in _owners(state):
        holds = getattr(owner, "_research_holds", {})
        for item in holds.values():
            yield from item["scopes"]
        records = getattr(owner, "_child_dispatches", {})
        for key in owner.hook_state.get("_unconfirmed_tool_calls") or ():
            if key in holds:
                continue
            if key.startswith("background:") and (record := records.get(key.partition(":")[2])):
                yield from _child_scopes(owner, record)
            else:
                yield {}


def _safe_dispatch(state, args):
    if not isinstance(args, dict) or args.get("resume_run_id") not in (None, "", "fresh"):
        return False
    for owner in _owners(state):
        pending = owner.hook_state.get("_unconfirmed_tool_calls") or {}
        for key, record in getattr(owner, "_child_dispatches", {}).items():
            if not (
                record.get("unconfirmed")
                or record.get("call_id") in pending
                or "background:" + key in pending
            ):
                continue
            if record.get("node_type") == args.get("node_type"):
                execution = record.get("execution") or {}
                if (
                    args.get("task_id")
                    and args["task_id"] == record.get("task_id")
                    or (args.get("node_inputs") or {}) == (execution.get("node_inputs") or {})
                ):
                    return False
    return True


def blocked(state, name, args):
    """Additional restrictions only. Ordinary grant, sandbox and budget checks still run."""
    from core.tool_registry import is_read_only

    if not active(state):
        pending = getattr(state, "hook_state", {}).get("_unconfirmed_tool_calls")
        return bool(pending) and not is_read_only(name, args)
    if is_read_only(name, args):
        return False
    scopes = list(_restrictions(state))
    if not scopes:
        return False
    if name in {"web_search", "web_fetch", "write_scratchpad", "consult_other_model"}:
        return False
    if name == "runtime_control" and args.get("action") in {
        "observe_later",
        "research_blocked",
        "resolve_research",
    }:
        return False
    if name in _DISPATCH:
        jobs = args.get("jobs") if name == "run_nodes_parallel" else [args]
        return not isinstance(jobs, list) or not all(_safe_dispatch(state, job) for job in jobs)
    if name in {"run_bash", "execute_python"} and not any(
        key in args for key in ("workspace", "requirements", "managed")
    ):
        from core import sandbox
        from core.execution_target import current

        if current().is_local and sandbox.shell_is_read_only(state):
            # This process can only write private, ephemeral scratch.
            return False
    candidate = _scope(state, name, args)
    for scope in scopes:
        if not scope or not candidate:
            return True
        if ("external_scheduler" in scope or "external_scheduler" in candidate) and (
            "workspace" not in candidate or "external_scheduler" in candidate
        ):
            return True
        if "resource" in scope and scope.get("resource") == candidate.get("resource"):
            return True
        if "workspace" in scope and "workspace" in candidate:
            left, right = scope["workspace"], candidate["workspace"]
            if not left or not right or not all(left) or not all(right):
                return True
            from pathlib import Path

            if any(Path(a).is_relative_to(b) or Path(b).is_relative_to(a)
                   for a in left for b in right):
                return True
    return False


async def remote_alias_conflict(state, name, args):
    """Two project resources can point at the same remote account under different names."""
    if name not in _REMOTE and name != "submit_job":
        return False
    from core.tool_registry import is_read_only

    if not active(state) or is_read_only(name, args):
        return False
    protected = {s["resource"] for s in _restrictions(state) if "resource" in s}
    if not protected:
        return False
    import asyncio

    from core.remote_resources import call

    target = str(args.get("resource_id") or "").strip().casefold()
    try:
        async with asyncio.timeout(5):
            listing = await call(state, "list")
        hosts = {}
        for row in listing.get("resources", ()):
            if row.get("provider") != "ssh" or str(row.get("project_id")) != str(state.project_id):
                continue
            config = row.get("config") or {}
            host = (config.get("ssh") or {}).get("host")
            observed = (config.get("observation") or {}).get("hostname")
            if host and observed:
                hosts[row["id"].casefold()] = {v.casefold().rstrip(".") for v in (host, observed)}
        return (
            listing.get("status") != "success"
            or not hosts.get(target)
            or any(
                not hosts.get(key) or not hosts[key].isdisjoint(hosts[target]) for key in protected
            )
        )
    except (TimeoutError, TypeError, AttributeError, KeyError):
        return True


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
