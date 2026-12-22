"""Durable host work phases, explicitly distinct from provider tool exchanges.

This dispatches through the ordinary node/permission/cancellation pipeline. It
does not call models from hooks, invent tool messages, or grant scientific pass.
Paused/unknown children remain exact pending owners for an integrating adapter.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from contextlib import contextmanager, asynccontextmanager
import hashlib
import json
from pathlib import Path
from typing import Any

from core.conversation_store import write_snapshot
from core.ledger import sha256_text
from core.secrets import redact

_ORIGIN: ContextVar[tuple[Any, str] | None] = ContextVar("runtime_phase_origin", default=None)
_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _owner(state) -> dict:
    return {"run_id": state.run_id, "node_type": state.node_type,
            "project_id": state.project_id, "session_id": state.session_id}


def _path(state) -> Path:
    return Path(state.root) / "runtime_phases.json"


def load(state) -> dict:
    return _load(_path(state), _owner(state))


def parent_subject(child, parent_type: str) -> dict:
    """Read only the phase bound to this physical child, including on resume."""
    parent = getattr(child, "parent_run_id", None)
    dispatch = getattr(child, "parent_dispatch_id", None)
    if not parent or not dispatch or Path(parent).name != parent or parent in {".", ".."}:
        return {}
    root = Path(child.root).parent / parent
    if root.is_symlink():
        return {}
    owner = {**_owner(child), "run_id": parent, "node_type": parent_type}
    saved = _load(root / "runtime_phases.json", owner, match_parent=True)
    for phase in saved["phases"].values():
        record = phase.get("dispatch") or {}
        if (record.get("dispatch_id") == dispatch and record.get("child_run_id") == child.run_id
                and phase["intent"].get("node_type") == child.node_type):
            return phase["intent"]["subject_identity"]
    return {}


def _load(path, owner, *, match_parent=False) -> dict:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema_version": 1, "owner": owner, "phases": {}}
    if match_parent and isinstance(saved, dict) and saved.get("owner") != owner:
        return {"phases": {}}
    if (not isinstance(saved, dict) or saved.get("schema_version") != 1
            or saved.get("owner") != owner or not isinstance(saved.get("phases"), dict)):
        raise ValueError("Runtime phase store does not belong to this exact owner")
    for key, phase in saved["phases"].items():
        if (not isinstance(phase, dict) or phase.get("phase_key") != key
                or not isinstance(phase.get("intent"), dict)
                or phase.get("intent_sha256") != _digest(phase["intent"])):
            raise ValueError("Runtime phase intent changed or is unreadable")
        record = phase.get("dispatch")
        if record is not None:
            if (not isinstance(record, dict) or record.get("origin") != "runtime_phase"
                    or record.get("phase_key") != key or not record.get("dispatch_id")
                    or "call_id" in record or not isinstance(record.get("execution"), dict)):
                raise ValueError("Invalid runtime phase dispatch owner")
            frozen = {k: v for k, v in record.items() if k not in {"child_run_id", "finished", "record_sha256"}}
            if record.get("record_sha256") != _digest(frozen):
                raise ValueError("Runtime phase execution arguments changed")
        result = phase.get("result")
        if result is not None and (not isinstance(result, dict) or phase.get("result_sha256") != _digest(result)):
            raise ValueError("Runtime phase saved result changed")
        if record is not None and "finished" in record and record["finished"] != result:
            raise ValueError("Runtime phase has inconsistent result receipts")
    return saved


def _save(state, saved) -> None:
    write_snapshot(_path(state), saved)


@asynccontextmanager
async def _exclusive_owner(state):
    from shared.lib import filelock
    key = (id(asyncio.get_running_loop()), str(Path(state.root).resolve()))
    lock = _LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        # The ordinary executor owns one live run. Also refuse a second OS
        # process at this actual phase boundary instead of racing its store.
        with filelock.exclusive(_path(state).with_suffix(".lock"), blocking=False):
            yield


def _pending_provider(state) -> bool:
    from core.child_dispatch import checkpoint
    from core.conversation_store import unresolved_tool_calls, jsonable_to_msg

    saved = checkpoint(state) or {}
    return bool(state.hook_state.get("_current_tool_call_id_being_executed")
                or unresolved_tool_calls([jsonable_to_msg(row) for row in saved.get("messages") or []]))


@contextmanager
def _origin(state, phase_key):
    if _pending_provider(state) or current(state):
        raise ValueError("A runtime phase cannot replace an outstanding provider exchange or phase")
    token = _ORIGIN.set((state, phase_key))
    try:
        yield
    finally:
        _ORIGIN.reset(token)


def current(state) -> str | None:
    owner = _ORIGIN.get()
    return owner[1] if owner is not None and owner[0] is state else None


def prepare_dispatch(state, dispatch: dict) -> bool:
    """Called by the ordinary dispatcher before it allocates a child."""
    key = current(state)
    if key is None:
        return False
    saved = load(state)
    phase = saved["phases"][key]
    if phase.get("dispatch") is not None:
        raise ValueError("A runtime phase already owns its original dispatch")
    record = redact({**dispatch, "origin": "runtime_phase", "phase_key": key})
    record["record_sha256"] = _digest(record)
    phase["dispatch"] = record
    _save(state, saved)
    state.append_transcript("runtime_phase_dispatch_prepared", phase_key=key,
        intent_sha256=phase["intent_sha256"], dispatch_id=record["dispatch_id"], origin="runtime_phase")
    return True


def _find_dispatch(state, dispatch_id):
    if not dispatch_id or not _path(state).exists():
        return None, None
    saved = load(state)
    matches = [phase for phase in saved["phases"].values()
               if (phase.get("dispatch") or {}).get("dispatch_id") == dispatch_id]
    if len(matches) > 1:
        raise ValueError("Runtime dispatch has multiple phase owners")
    return saved, matches[0] if matches else None


def bind_dispatch(state, dispatch_id, child) -> bool:
    saved, phase = _find_dispatch(state, dispatch_id)
    if phase is None:
        return False
    record = phase["dispatch"]
    from core.naming import same_node
    if (not same_node(child.node_type, record["node_type"])
            or child.project_id != state.project_id or child.session_id != state.session_id):
        raise ValueError("Runtime phase child has a different node/project/session")
    previous = record.get("child_run_id")
    if previous and previous != child.run_id:
        raise ValueError("Runtime phase cannot bind a replacement child")
    record["child_run_id"] = child.run_id
    _save(state, saved)
    state.append_transcript("runtime_phase_child_bound", phase_key=phase["phase_key"],
        dispatch_id=dispatch_id, child_run_id=child.run_id, origin="runtime_phase")
    return True


def _ack_finished(state, saved, phase):
    """Recover the actual UI fact if result commit preceded its event."""
    if phase.get("result") is None or phase.get("finished_event_recorded"):
        return
    result = phase["result"]
    record = phase.get("dispatch") or {}
    state.append_transcript("runtime_phase_finished", phase_key=phase["phase_key"],
        dispatch_id=record.get("dispatch_id"), child_run_id=record.get("child_run_id"), origin="runtime_phase",
        child_status=result.get("child_status"), status=result.get("status"))
    phase["finished_event_recorded"] = True
    _save(state, saved)


def finish_dispatch(state, dispatch_id, result=None) -> tuple[bool, dict | None]:
    saved, phase = _find_dispatch(state, dispatch_id)
    if phase is None:
        return False, None
    record = phase["dispatch"]
    if result is not None and "finished" not in record:
        if record.get("child_run_id") != result.get("child_run_id"):
            raise ValueError("Runtime phase result belongs to another child")
        record["finished"] = result
        phase["result"] = result
        phase["result_sha256"] = _digest(redact(result))
        _save(state, saved)
    _ack_finished(state, saved, phase)
    return True, record.get("finished")


def _validate_subject(state, identity: dict, *, node_type=None) -> None:
    if not isinstance(identity, dict):
        raise ValueError("Runtime phase requires an exact native subject identity")
    if identity.keys() & {"study_returns", "review_return", "blocked_run_id"}:
        from core.result_review import validate_assignment
        validate_assignment(state, node_type, identity)
        return
    records = state.artifact_versions(identity.get("artifact_id") or "")
    subject = next((r for r in records if r.get("version") == identity.get("version")), None)
    if (not subject or subject.get("content_hash") != identity.get("content_hash")
            or subject.get("content_hash") != sha256_text(subject.get("content") or "")
            or (subject.get("metadata") or {}).get("evidence_revision") != identity.get("evidence_revision")):
        raise ValueError("Runtime phase native subject identity is unavailable or changed")
    from core.artifact_provenance import true_producer
    if true_producer(subject) != (state.node_type, state.run_id):
        raise ValueError("Runtime phase subject was not produced by its actual owner")


def _phase_result(phase, result, *, pending=False) -> dict:
    record = phase.get("dispatch") or {}
    return {**result, "runtime_phase": {"phase_key": phase["phase_key"],
        "intent_sha256": phase["intent_sha256"], "dispatch_id": record.get("dispatch_id"),
        "child_run_id": record.get("child_run_id"), "origin": "runtime_phase",
        "pending": pending}}


async def _await_child(state, phase_key, awaitable):
    """Propagate real Stop, letting the ordinary child settle its own lifecycle."""
    from core import cancellation
    from core.pause import find_child_state

    task = asyncio.ensure_future(awaitable)
    try:
        while not task.done():
            signal = cancellation.signal_for(state)
            if signal:
                phase = load(state)["phases"][phase_key]
                child = find_child_state((phase.get("dispatch") or {}).get("child_run_id"))
                if child is not None:
                    cancellation.execution_for(child).interrupt(signal)
            await asyncio.wait({task}, timeout=0.2)
        result = task.result()
        signal = cancellation.signal_for(state)
        if signal:
            raise cancellation.RunCancelled("runtime_phase.child_settled", signal)
        return result
    finally:
        if not task.done():
            # Process/outer task cancellation is distinct from a normal Stop.
            # Keep the durable phase handle; never manufacture completion.
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def dispatch_child(state, *, phase_key: str, request_identity: str, subject_identity: dict,
                         node_type: str, node_inputs: dict, forward_artifact_ids: list[str] | None = None,
                         read_only: bool = True) -> dict:
    """Issue or reconcile exactly one ordinary child for a host work phase.

    A paused/unknown result is retained, never converted into unavailable or a
    fresh dispatch. The integrating owner must supply actual phase continuation.
    """
    from core import child_dispatch
    from core.job_wait import check_cancelled
    from shared.tools.run_node import _run_node_tool, _resume_child_dispatch, run_has_live_executor
    from core.pause import get_paused_run
    from core.conversation_store import UnconfirmedToolOutcome

    if not isinstance(phase_key, str) or not phase_key.strip() or not isinstance(request_identity, str) or not request_identity:
        raise ValueError("Runtime phase needs an explicit work key and actual request identity")
    if not isinstance(node_inputs, dict):
        raise ValueError("Runtime phase inputs must be an object")
    async with _exclusive_owner(state):
        check_cancelled(state)
        if _pending_provider(state):
            raise ValueError("Runtime work cannot borrow an outstanding provider exchange")
        _validate_subject(state, subject_identity, node_type=node_type)
        intent = redact({"request_identity": request_identity, "subject_identity": subject_identity,
            "node_type": node_type, "node_inputs": node_inputs,
            "forward_artifact_ids": forward_artifact_ids or [], "read_only": bool(read_only)})
        saved = load(state)
        phase = saved["phases"].get(phase_key)
        # A receipt cannot originate a new coordinator assignment. An older
        # bound child may still be reconciled by its exact durable handle.
        existing = phase and (phase.get("result") is not None
                              or (phase.get("dispatch") or {}).get("child_run_id"))
        if state.node_type == "_orchestrator" and not existing:
            raise ValueError("New coordinator assignments require an explicit run_node call")
        if phase is None:
            phase = {"phase_key": phase_key, "intent": intent, "intent_sha256": _digest(intent)}
            saved["phases"][phase_key] = phase
            _save(state, saved)
            state.append_transcript("runtime_phase_prepared", phase_key=phase_key,
                request_identity=request_identity, subject_identity=subject_identity, origin="runtime_phase")
        elif phase["intent_sha256"] != _digest(intent):
            raise ValueError("Existing runtime phase key refers to different work or subject")
        if phase.get("result") is not None:
            _ack_finished(state, saved, phase)
            return _phase_result(phase, phase["result"])
        record = phase.get("dispatch")
        try:
            with _origin(state, phase_key):
                if record:
                    child_id = record.get("child_run_id")
                    if child_id:
                        _, summary = child_dispatch.child_facts(state, record)
                        paused = get_paused_run(child_id)
                        if paused is not None:
                            result = {"status": "pause", "child_run_id": child_id,
                                      "pause_event": paused.pause_event.to_dict()}
                            return _phase_result(phase, result, pending=True)
                        if run_has_live_executor(child_id):
                            return _phase_result(phase, {"status": "unknown", "child_run_id": child_id,
                                "do_not_resubmit": True, "note": "Original runtime phase child still has an executor."}, pending=True)
                        if summary is None and (phase.get("waiting") or {}).get("status") == "unknown":
                            return _phase_result(phase, phase["waiting"], pending=True)
                    elif (phase.get("waiting") or {}).get("status") == "unknown":
                        return _phase_result(phase, phase["waiting"], pending=True)
                    result = await _await_child(state, phase_key, _resume_child_dispatch(state, record))
                else:
                    result = await _await_child(state, phase_key, _run_node_tool(state, node_type=node_type, node_inputs=node_inputs,
                        forward_artifact_ids=forward_artifact_ids or [], read_only=read_only))
        except UnconfirmedToolOutcome as exc:
            bound = load(state)["phases"][phase_key].get("dispatch") or {}
            result = {"status": "unknown", "child_run_id": bound.get("child_run_id"),
                      "do_not_resubmit": True, "error": str(exc)}
        latest = load(state)
        phase = latest["phases"][phase_key]
        pending = (result.get("status") in {"pause", "unknown"} or result.get("do_not_resubmit")
                   or result.get("outcome") == "unknown")
        if pending:
            phase["waiting"] = result
            _save(state, latest)
            state.append_transcript("runtime_phase_waiting", phase_key=phase_key,
                child_run_id=(phase.get("dispatch") or {}).get("child_run_id"), status=result.get("status"), origin="runtime_phase")
        elif phase.get("result") is None:
            # A real pre-dispatch refusal/unavailable result is also an outcome;
            # no child or scientific opinion is invented to make it look done.
            phase["result"] = result
            phase["result_sha256"] = _digest(redact(result))
            _save(state, latest)
            _ack_finished(state, latest, phase)
        return _phase_result(phase, result, pending=bool(pending))
