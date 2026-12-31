"""A parent call keeps its child handles in its existing messages checkpoint.

This is a continuation of the original call, not another run lifecycle. The
executor binds a child before it can act; recovery enters the ordinary child
execution/finishing path with that exact handle.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from core.naming import canonical_node_fields, same_node
from core.tool_call_recovery import parse_tool_arguments


def checkpoint(state) -> dict | None:
    from core.conversation_store import checkpoint_path

    try:
        value = json.loads(checkpoint_path(state).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError("Invalid parent messages checkpoint")
    if "child_dispatches" in value:
        value["child_dispatches"] = canonical_node_fields(value["child_dispatches"])
    return value


def _save(state, value: dict, *, hook_updates=None) -> None:
    from core.conversation_store import checkpoint_path, state_snapshot, write_snapshot

    value.update(state_snapshot(state))
    if hook_updates:
        value["hook_state"].update(hook_updates)
    write_snapshot(checkpoint_path(state), value)
    if hook_updates:
        state.hook_state.update(hook_updates)
    state._child_dispatches = value.get("child_dispatches", {})


def prepare(state, dispatch: dict) -> None:
    """Save the selected execution arguments before any child is launched."""
    from core import runtime_phase
    if runtime_phase.prepare_dispatch(state, dispatch):
        return
    value = checkpoint(state)
    call_id = state.hook_state.get("_current_tool_call_id_being_executed")
    if not value or not call_id or value.get("tool_dispatch") != call_id:
        return  # direct CLI/internal calls have no suspended parent exchange
    records = value.setdefault("child_dispatches", {})
    records[dispatch["dispatch_id"]] = {**dispatch, "call_id": call_id,
                                        "platform_run_id": getattr(state, "platform_run_id", None)}
    updates = None
    if dispatch.get("assessment_subject"):
        # Consume the evidence reference in the same write as the accepted
        # tool dispatch, including if the worker stops before the child binds.
        from core.result_review import accepted
        updates = accepted(state, dispatch)
    _save(state, value, hook_updates=updates)


def bind(state, dispatch_id: str, child) -> None:
    """Must succeed before the child executes its first side effect."""
    value = checkpoint(state) or {}
    record = value.get("child_dispatches", {}).get(dispatch_id)
    if record is None:
        from core import runtime_phase
        runtime_phase.bind_dispatch(state, dispatch_id, child)
        return
    if not same_node(record["node_type"], child.node_type):
        raise ValueError("Child handle belongs to a different node")
    previous = record.get("child_run_id")
    if previous and previous != child.run_id:
        raise ValueError("An accepted child dispatch cannot change its run")
    record["child_run_id"] = child.run_id
    _save(state, value)


def finished(state, dispatch_id: str, result: dict | None = None):
    value = checkpoint(state)
    record = (value or {}).get("child_dispatches", {}).get(dispatch_id)
    if record is None:
        from core import runtime_phase
        _, saved = runtime_phase.finish_dispatch(state, dispatch_id, result)
        return saved
    if result is not None:
        record["finished"] = result
        record.pop("unconfirmed", None)
        _save(state, value)
    return record.get("finished")


async def restore_paused_child(state, call_id: str, run_id: str) -> dict | None:
    from core import tool_registry

    saved = checkpoint(state)
    matches = [
        record
        for record in (saved or {}).get("child_dispatches", {}).values()
        if record.get("call_id") == call_id and record.get("child_run_id") == run_id
    ]
    imported = None
    if not matches and saved and not saved.get("child_dispatches"):
        # Bounded pre-handle migration: the existing owner proves its exact
        # call/dispatch/child edge. Never infer a child from node type or age.
        call = next((call for message in saved.get("messages", [])
                     for call in message.get("tool_calls") or [] if call.get("id") == call_id), None)
        if call:
            owner = tool_registry.get_tool(call["function"]["name"])
            if owner and callable(owner.interrupted_recovery):
                arguments = parse_tool_arguments(call["function"].get("arguments"))
                imported = await owner.interrupted_recovery(arguments, state=state, tool_call_id=call_id)
                saved = checkpoint(state)
                matches = [record for record in (saved or {}).get("child_dispatches", {}).values()
                           if record.get("call_id") == call_id and record.get("child_run_id") == run_id]
    if len(matches) != 1:
        raise ValueError("Paused child has no exact saved execution handle")
    if imported is not None:
        recovered = imported
    else:
        record = matches[0]
        owner = tool_registry.get_tool(record.get("owner_tool", "run_node"))
        recovered = await owner.interrupted_recovery(
            {"_resume_dispatch_id": record["dispatch_id"]}, state=state, tool_call_id=call_id
        )
    if isinstance(recovered, dict) and isinstance(recovered.get("result"), dict):
        recovered = {**recovered, "result": await finish_paused_tool(
            state, call_id, run_id, recovered["result"])}
    return recovered


async def finish_paused_tool(state, call_id: str, run_id: str, child_result: dict, *, messages=None) -> dict:
    """Finish the original tool owner after its exact nested child is terminal.

    A typed tool may use run_node internally. Its coroutine ended at the pause;
    the child's receipt alone is not the typed tool's completion. Both live
    cascade and process-loss restoration use the owner's existing recovery
    contract before making the original receipt visible to the parent model.
    """
    import inspect

    from core import cancellation, tool_registry
    from core.conversation_store import UnconfirmedToolOutcome, tool_result_is_unconfirmed

    # An unresolved physical owner is not a terminal child to collect. In
    # particular, a typed wrapper may not turn it into an ordinary retry error.
    if child_result.get("status") == "pause" or tool_result_is_unconfirmed(child_result):
        return child_result
    saved = checkpoint(state) or {}
    original_messages = (saved.get("messages") or []) if messages is None else messages
    call = next((call for message in reversed(original_messages)
                 for call in ((message.get("tool_calls") if isinstance(message, dict) else message.tool_calls) or [])
                 if call.get("id") == call_id), None)
    name = ((call or {}).get("function") or {}).get("name")
    # Ordinary run_node already completed through _finish_child. It has no
    # additional outer owner, including legacy checkpoints without handles.
    if name == "run_node":
        return child_result

    def incomplete(reason):
        return {"status": "error", "error_code": "outer_tool_recovery_incomplete",
                "error": reason, "outer_tool": name, "child_run_id": run_id,
                "outer_tool_incomplete": True}

    matches = [record for record in saved.get("child_dispatches", {}).values()
               if record.get("call_id") == call_id and record.get("child_run_id") == run_id]
    if call is None or len(matches) != 1:
        return incomplete("Completed child has no exact original outer tool call")
    if name == matches[0].get("owner_tool", "run_node"):
        return child_result
    if child_result.get("child_run_id") != run_id or child_result.get("child_summary_unavailable"):
        return incomplete("Nested child completion has not been verified")
    owner = tool_registry.get_tool(name)
    if owner is None or not callable(owner.interrupted_recovery):
        return incomplete("Original outer tool has no completion recovery owner")
    try:
        arguments = parse_tool_arguments(call["function"].get("arguments"))
        # Native recovery belongs to this original parent run too; direct
        # calls must not bypass cancellation checks in tool/model throats.
        with cancellation.bind_run(state):
            cancellation.check("child_dispatch.finish_paused_tool")
            recovery = owner.interrupted_recovery(arguments, state=state, tool_call_id=call_id)
            if inspect.isawaitable(recovery):
                recovery = await recovery
        if isinstance(recovery, dict) and isinstance(recovery.get("result"), dict):
            return recovery["result"]
    except UnconfirmedToolOutcome:
        raise
    except cancellation.RunCancelled as exc:
        # The nested child has a known terminal receipt; only its remaining
        # typed-owner work is cancelled. Preserve that child's actual facts.
        return {**child_result, "status": "cancelled", "outer_tool": name,
                "outer_tool_incomplete": True, "cancel_meta": exc.signal}
    except Exception as exc:
        state.append_transcript("outer_tool_recovery_failed", tool_call_id=call_id,
                                name=name, child_run_id=run_id,
                                error=f"{type(exc).__name__}: {exc}")
        return incomplete(f"Original outer tool did not finish: {type(exc).__name__}: {exc}")
    return incomplete("Original outer tool could not confirm its existing result")


def load(state, call_id: str) -> list[dict]:
    value = checkpoint(state)
    if not value:
        return []
    from core.conversation_store import jsonable_to_msg, unresolved_tool_calls

    pending = unresolved_tool_calls(
        [jsonable_to_msg(message) for message in value.get("messages") or []]
    )
    last_result = next((message for message in reversed(value.get("messages") or [])
                        if message.get("role") == "tool" and message.get("tool_call_id") == call_id), {})
    try:
        receipt = json.loads(last_result.get("content") or "{}")
    except (TypeError, ValueError):
        receipt = {}
    paused = isinstance(receipt, dict) and receipt.get("status") == "pause" and receipt.get("child_run_id") and any(
        record.get("call_id") == call_id and record.get("child_run_id") == receipt.get("child_run_id")
        for record in value.get("child_dispatches", {}).values())
    # Compaction can evict the old model exchange before the next checkpoint.
    # The host's retained operation still owns the exact child handles.
    held = call_id in (value.get("research_holds") or {})
    if value.get("tool_dispatch") != call_id and call_id not in pending and not paused and not held:
        return []
    return [
        record
        for record in value.get("child_dispatches", {}).values()
        if record.get("call_id") == call_id
    ]


async def resume_background(state) -> None:
    """Ask each existing tool owner to rejoin its detached child handles."""
    from core import cancellation, tool_registry

    value = checkpoint(state)
    if not value:
        return
    state._child_dispatches = value.get("child_dispatches", {})
    for key, record in list(state._child_dispatches.items()):
        if record.get("background"):
            cancellation.check("resume_background")
            owner = tool_registry.get_tool(record["owner_tool"])
            if owner is None or not callable(owner.interrupted_recovery):
                raise ValueError("Background child has no execution owner")
            await owner.interrupted_recovery(
                {"_dispatch_id": key}, state=state, tool_call_id=record["call_id"]
            )


def release_background(state, run_id: str | None, *, dispatch_id: str | None = None) -> None:
    """A refusal before child binding can only settle its own exact dispatch."""
    value = checkpoint(state)
    if value:
        records = value.get("child_dispatches", {})
        for key, record in list(records.items()):
            if not record.get("background"):
                continue
            if dispatch_id:
                if key != dispatch_id or record.get("child_run_id") not in (None, run_id):
                    continue
            elif not run_id or record.get("child_run_id") != run_id:
                continue
            del records[key]
            state.hook_state.get("_unconfirmed_tool_calls", {}).pop("background:" + key, None)
        _save(state, value)


def unconfirmed_background(state) -> dict[str, str]:
    value = checkpoint(state)
    return {
        "background:" + key: record["node_type"]
        for key, record in (value or {}).get("child_dispatches", {}).items()
        if record.get("background") and record.get("unconfirmed")
    }


def mark_unconfirmed(state, dispatch_id: str) -> None:
    """Keep a suspended handle even when the child never supplied a usable ID."""
    value = checkpoint(state)
    record = (value or {}).get("child_dispatches", {}).get(dispatch_id)
    if record is not None:
        record["unconfirmed"] = True
        if record.get("background"):
            state.hook_state.setdefault("_unconfirmed_tool_calls", {})["background:" + dispatch_id] = (
                record["node_type"]
            )
        _save(state, value)


# Keep the existing entry point for background-only adapter integrations.
mark_background_unconfirmed = mark_unconfirmed


class ChildReceiptUnavailable(ValueError):
    """The bound child ended but its completion receipt cannot be read."""


def child_facts(state, record: dict, *, observe: Callable[[dict], None] | None = None) -> tuple[Path, dict | None]:
    """Inspect one bound child, never choose a child by node type or recency.

    Callers may collect related events during the same scan. Those observations
    alone never establish a return without the matching terminal summary.
    """
    run_id = record["child_run_id"]
    if not isinstance(run_id, str) or Path(run_id).name != run_id or run_id in (".", ".."):
        raise ValueError("Invalid child run handle")
    root = state.root.parent / run_id
    if not root.is_dir():
        raise FileNotFoundError(f"Original child run is missing: {run_id}")
    terminal = None
    identity = None
    path = root / "transcript.jsonl"
    if not path.exists():
        return root, None  # bound before run_start; no child action has executed
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if observe is not None:
                observe(event)
            if event.get("event") == "run_start":
                if (
                    not same_node(event.get("node_type"), record["node_type"])
                    or event.get("session_id") != state.session_id
                ):
                    raise ValueError("Original child identity does not match its parent")
                identity = event
                terminal = None
            elif event.get("event") == "run_end":
                terminal = event
    if identity is not None:
        if (
            identity.get("parent_run_id") != state.run_id
            or identity.get("parent_dispatch_id") != record["dispatch_id"]
        ):
            raise ValueError("Original child has a different dispatch owner")
        for key in ("task_instance_uuid", "task_contract_digest"):
            expected = record["execution"].get(key)
            if expected is not None and identity.get(key) != expected:
                raise ValueError("Original child has a different task identity")
    if (root / "pause_pending.json").exists() or (terminal or {}).get("status") == "paused":
        return root, None  # executor restores the original pause, without a model turn
    if terminal is not None and identity is not None:
        try:
            summary = json.loads((root / "summary.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            raise ChildReceiptUnavailable(
                f"Original child {run_id} ended without a readable completion receipt"
            ) from exc
        if summary.get("run_id") != run_id or summary.get("status") != terminal.get("status"):
            raise ValueError("Original child completion receipt is inconsistent")
        return root, summary
    return root, None
