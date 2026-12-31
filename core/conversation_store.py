"""orchestrator 对话持久化 —— chat.py 与 run_e2e_dogfood.py 共用的唯一读写实现。

根因（2026-07-08 实测事故）：两个入口各自维护一份 conversation.json 读写，
run_e2e_dogfood.py 写 **list**（裸 messages 数组），chat.py 写 **dict**（含
tokens_used / scratchpad / hook_state 元数据）且读取时假定 dict —— 用 dogfood
跑完的项目换 chat.py 续连直接 `'list' object has no attribute 'get'` 崩溃。
且 list 格式把 scratchpad / hook_state 全丢了：换入口续连后 scratchpad 为空
→ first-turn 引导重复注入 → 模型把引导文 echo 进回复，二次污染对话。

持久化格式是跨入口契约，必须单一实现。本模块是唯一合法读写点；两个入口
（以及未来任何新入口）一律 import 这里，不得自带副本。

格式：dict（schema 见 save_conversation）。load 向后兼容旧 list 格式
（只有 messages、无元数据），读到后下次 save 自动升级为 dict。
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from uuid import uuid4

from core.checkpoint_history import BLOCK_SIZE, BlockVersions, CheckpointHistory
from core.llm import LLMMessage
from core.state import State
from core.tool_call_recovery import parse_tool_arguments


def _clone_checkpoint(path: Path, staged: Path) -> bool:
    """Seed the private staging file from a complete prior snapshot when possible."""
    from core.materials import clone_file_descriptor

    try:
        previous = path.lstat()
        # Opening, cloning and checking a small file costs more than writing it.
        if previous.st_size < 256 * 1024 or not stat.S_ISREG(previous.st_mode):
            return False
        with path.open("rb") as prior:
            if not clone_file_descriptor(prior.fileno(), staged):
                return False
        # Clones can inherit the source permissions, including read-only mode.
        staged.chmod(0o600)
        return True
    except OSError:
        staged.unlink(missing_ok=True)
        return False


def _write_segments(stream, segments, *, cloned):
    # Verify the staged bytes themselves. An intervening child dispatch, edit or
    # failed write can make the current file different from the in-memory cache.
    for text in segments:
        data = text.encode("utf-8", "backslashreplace")
        if cloned:
            offset = stream.tell()
            if stream.read(len(data)) == data:
                continue
            stream.seek(offset)
        stream.write(data)
    if cloned:
        stream.truncate()


def write_snapshot(path: Path, payload: dict, *, history: CheckpointHistory | None = None,
                   blocks: BlockVersions | None = None) -> None:
    """Publish a self-contained, fsynced snapshot at every recovery boundary."""
    from core.secrets import redact

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".snapshot-{uuid4().hex}.tmp")
    try:
        cloned = history is not None and _clone_checkpoint(path, tmp)
        if cloned:
            stream = tmp.open("r+b")
        else:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            stream = (os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace")
                      if history is None else os.fdopen(fd, "wb"))
        with stream:
            if history is None:
                json.dump(redact(payload), stream, ensure_ascii=False)
            else:
                _write_segments(stream, history.segments(payload, blocks), cloned=cloned)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


class UnconfirmedToolOutcome(RuntimeError):
    """A saved call intent has no saved result; replaying it could repeat effects."""

    code = "unconfirmed_tool_outcome"


def tool_result_is_unconfirmed(value) -> bool:
    return isinstance(value, dict) and bool(
        (value.get("outcome") == "unknown" and value.get("do_not_resubmit"))
        or value.get("paused_jobs"))


def _replay_tool_calls(messages, pending, paused, *, include_unconfirmed=True):
    for message in messages:
        if message.role == "assistant":
            for call in message.tool_calls or []:
                call_id = str(call.get("id"))
                paused.discard(call_id)  # A provider can reuse an already settled ID.
                pending[call_id] = (call.get("function") or {}).get("name", "unknown")
        elif message.role == "tool" and message.tool_call_id:
            if include_unconfirmed:
                try:
                    value = json.loads(message.content or "null")
                except (ValueError, TypeError):
                    value = None
                if isinstance(value, dict) and value.get("status") == "pause":
                    paused.add(message.tool_call_id)
                if tool_result_is_unconfirmed(value):
                    continue
            pending.pop(message.tool_call_id, None)
    return pending, paused


class _ToolCallPrefix:
    """Recovery projection at a verified block boundary, private to one run."""

    def __init__(self, blocks: BlockVersions, pending: dict[str, str], paused: set[str]):
        self.blocks = blocks
        self.pending = pending
        self.paused = paused

    def extend(self, messages, blocks: BlockVersions) -> _ToolCallPrefix:
        if blocks == self.blocks:
            return self
        suffix = messages[len(self.blocks) * BLOCK_SIZE:len(blocks) * BLOCK_SIZE]
        pending, paused = _replay_tool_calls(suffix, self.pending.copy(), self.paused.copy())
        return _ToolCallPrefix(blocks, pending, paused)


def tool_call_state(messages, *, include_unconfirmed=True, state: State | None = None,
                    blocks: BlockVersions | None = None) -> tuple[dict[str, str], set[str]]:
    """Reuse checkpoint versions to resolve only the changing receipt suffix."""
    if state is None or blocks is None or not include_unconfirmed:
        return _replay_tool_calls(messages, {}, set(), include_unconfirmed=include_unconfirmed)

    # Keep just two boundaries: the complete blocks, and those blocks plus
    # the unfinished tail. Never retain receipt text or mutate a prior result.
    prefix, current = getattr(state, "_checkpoint_tool_calls", (None, None))
    if current is None or current.blocks != blocks:
        if prefix is None or blocks[:len(prefix.blocks)] != prefix.blocks:
            prefix = _ToolCallPrefix((), {}, set())
        prefix = prefix.extend(messages, blocks[:len(messages) // BLOCK_SIZE])
        current = prefix.extend(messages, blocks)
        state._checkpoint_tool_calls = prefix, current
    # Callers add held tools and reconcile approvals on their returned state.
    return current.pending.copy(), current.paused.copy()


def unresolved_tool_calls(messages, *, include_unconfirmed=True) -> dict[str, str]:
    return tool_call_state(messages, include_unconfirmed=include_unconfirmed)[0]


def _planned_ids(checkpoint: dict) -> set[str]:
    latest = next((message for message in reversed(checkpoint.get("messages") or [])
                   if message.get("role") == "assistant"), {})
    return {call["id"] for call in latest.get("tool_calls") or () if call.get("id")}


def dispatch_anchors(checkpoint: dict | None) -> dict[str, str]:
    if not isinstance(checkpoint, dict):
        return {}
    anchors = dict(checkpoint.get("tool_dispatches") or {})
    current = checkpoint.get("tool_dispatch")
    if current and checkpoint.get("written_at"):
        anchors.setdefault(current, checkpoint["written_at"])
    return anchors


def _place_tool_receipt(messages, actual):
    call_id = actual.tool_call_id
    # A provider can reuse a previously settled ID. Only touch the latest call.
    index = next(i + 1 for i in reversed(range(len(messages)))
                 if any(c.get("id") == call_id for c in (messages[i].tool_calls or [])))
    while index < len(messages) and messages[index].role == "tool":
        if messages[index].tool_call_id == call_id:
            messages[index] = actual
            return
        index += 1
    messages.insert(index, actual)


def project_live_calls(state, messages, active):
    """Render a suspended call only in the standby view, never in recovery.

    A live child and the parent's dispatch must agree on the exact edge.
    A same-type sibling cannot establish what happened to an older call.
    """
    pending = unresolved_tool_calls(messages, include_unconfirmed=False)
    records = getattr(state, "_child_dispatches", {})
    unconfirmed = state.hook_state.get("_unconfirmed_tool_calls") or {}
    for run in active:
        child = run.state
        record = records.get(child.parent_dispatch_id)
        if (not record or child.parent_run_id != state.run_id
                or record.get("child_run_id") != run.run_id
                or record.get("finished") is not None or record.get("unconfirmed")):
            continue
        call_id = record.get("call_id")
        if call_id not in pending or call_id in unconfirmed:
            continue
        observation = {
            "status": "running",
            "child_run_id": run.run_id,
            "do_not_resubmit": True,
            "note": "接话时原任务仍在执行，最新状态见运行快照。",
        }
        _place_tool_receipt(messages, LLMMessage(
            role="tool", name=pending[call_id], tool_call_id=call_id,
            content=json.dumps(observation, ensure_ascii=False)))


def restore_recorded_tool_results(state, messages, *, turn: int,
                                  checkpoint: dict | None = None) -> None:
    """Recover confirmed results from the existing transcript, never rerun effects."""
    pending = unresolved_tool_calls(messages)
    if not pending or not state.transcript_path.is_file():
        return
    results = {}
    anchors = dispatch_anchors(checkpoint)
    # A parallel read has a persisted plan but no individual effect dispatch.
    # Only receipts from this batch can finish it after an interrupted commit.
    if checkpoint and "tool_dispatches" in checkpoint and checkpoint.get("written_at"):
        for call_id in _planned_ids(checkpoint):
            anchors.setdefault(call_id, checkpoint["written_at"])
    workspace = conversation_workspace(state)
    with state.transcript_path.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            # This transcript spans studies. A later turn can receive the
            # same provider call ID, even after the saved dispatch anchor.
            if record.get("conversation_workspace") != workspace:
                continue
            call_id = record.get("tool_call_id")
            if call_id in anchors:
                # Tool-call IDs can be reused by a provider on a later request.
                # A result before this dispatch's checkpoint cannot confirm it.
                from datetime import datetime

                try:
                    at = datetime.fromisoformat(str(record.get("at", "")).replace("Z", "+00:00"))
                    after = datetime.fromisoformat(anchors[call_id].replace("Z", "+00:00"))
                except (KeyError, TypeError, ValueError):
                    continue
                if at < after:
                    continue
            if (record.get("event") in {"tool_result", "tool_result_recovered"} and call_id in pending
                    and isinstance(record.get("content"), str)):
                results[call_id] = record
    updated = list(messages)
    for call_id, record in results.items():
        actual = LLMMessage(role="tool", tool_call_id=call_id, name=record.get("name"),
                            content=record["content"])
        _place_tool_receipt(updated, actual)
    render_context_change(state, messages, updated, turn=turn, source="recorded_tool_result_restored")


def retire_undispatched_calls(state, messages, *, checkpoint: dict | None,
                              selected_wait: dict | None, turn: int) -> bool:
    """Distinguish a saved plan from its one sequential in-flight operation.

    The cursor lives in messages_checkpoint, alongside the call intents/results.
    A registered blocking wait also proves later calls in its batch had not run.
    Legacy checkpoints without either fact remain conservative.
    """
    pending = unresolved_tool_calls(messages)
    planned = set()
    if isinstance(checkpoint, dict) and "tool_dispatch" in checkpoint:
        planned = (_planned_ids(checkpoint) & set(pending)) - set(dispatch_anchors(checkpoint))
    elif selected_wait and not selected_wait.get("finished"):
        wait_id = selected_wait.get("tool_call_id")
        for message in messages:
            ids = [c.get("id") for c in (message.tool_calls or [])]
            if wait_id in ids:
                planned.update(set(ids[ids.index(wait_id) + 1:]) & set(pending))
    planned.difference_update(getattr(state, "_research_holds", {}))
    if not planned:
        return False
    updated = list(messages)
    for call_id in planned:
        actual = LLMMessage(role="tool", tool_call_id=call_id, name=pending[call_id],
                            content=json.dumps({"status": "deferred", "executed": False,
                                "note": "Planned call was not dispatched before interruption. "
                                        "Replan from the confirmed results."}))
        _place_tool_receipt(updated, actual)
    render_context_change(state, messages, updated, turn=turn, source="undispatched_calls_retired")
    return True


def retire_cancelled_dispatches(state, messages, cancelled_run_ids):
    """Settle the cancelled local continuation before any recovery owner can execute.

    The App owns cancellation. The checkpoint owns the original tool and child
    identities. Known tool results survive, as do external jobs and their files.
    """
    from core import child_dispatch, job_wait
    from datetime import datetime

    if not cancelled_run_ids:
        return
    wait = job_wait.load(state)
    wait_owner = wait and wait.get("platform_run_id")
    # The wait outlives tool settlement, and may even precede the first
    # checkpoint. Retire only the local observation, never the physical job.
    if wait_owner and wait_owner in cancelled_run_ids:
        job_wait.acknowledge(state)
        wait = None
    saved = child_dispatch.checkpoint(state)
    if not saved:
        return
    handles = saved.get("child_dispatches", {})
    pending = unresolved_tool_calls(messages)
    if not (pending or handles or wait):
        return
    owner = saved.get("platform_run_id")
    dispatch_owners = {}
    if not owner or any(not record.get("platform_run_id") for record in handles.values()):
        # Legacy checkpoints predate the durable App run ID. Reconstruct only
        # from the session's actual request and dispatch events up to this write.
        through = saved.get("written_at")
        if through and state.transcript_path.is_file():
            boundary = datetime.fromisoformat(through.replace("Z", "+00:00"))
            current = None
            with state.transcript_path.open() as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if datetime.fromisoformat(row["at"].replace("Z", "+00:00")) > boundary:
                            break
                    except (KeyError, ValueError, TypeError):
                        continue
                    if row.get("event") == "platform_request_start":
                        operation, _, run_id = str(row.get("request_id") or "").partition("-")
                        current = run_id if operation in {"turn", "unattended"} else None
                    if row.get("event") == "subagent_call_start":
                        dispatch_owners[row.get("dispatch_id")] = current
            owner = owner or current
    retired = {}
    for key, row in handles.items():
        handle_owner = row.get("platform_run_id") or dispatch_owners.get(key)
        # The dispatch was attached after written_at, without changing that
        # timestamp. The in-flight foreground cursor identifies its owner.
        if not handle_owner and row.get("call_id") == saved.get("tool_dispatch"):
            handle_owner = owner
        if handle_owner in cancelled_run_ids:
            retired[key] = row
    cancelled_owner = owner in cancelled_run_ids
    if not (cancelled_owner or retired):
        return
    restore_recorded_tool_results(state, messages, turn=0, checkpoint=saved)
    pending = unresolved_tool_calls(messages)
    saved_pending = unresolved_tool_calls([jsonable_to_msg(m) for m in saved.get("messages", [])])
    call_ids = {row.get("call_id") for row in retired.values()}
    if cancelled_owner:
        call_ids.update(saved_pending)
    updated = list(messages)
    for call_id in call_ids:
        if call_id in pending:
            result = {"status": "cancelled", "local_continuation_cancelled": True,
                      "physical_outcome": "unconfirmed", "do_not_resubmit": True}
            _place_tool_receipt(updated, LLMMessage(role="tool", tool_call_id=call_id,
                                name=pending[call_id], content=json.dumps(result)))
    render_context_change(state, messages, updated, turn=0, source="app_run_cancelled")
    if wait and not wait_owner:
        # Legacy records can identify the cancelled wait through a call
        # or, when there was no call ID, the owning checkpoint.
        wait_call = wait.get("tool_call_id")
        if (wait_call and wait_call in call_ids) or (not wait_call and cancelled_owner):
            job_wait.acknowledge(state)
    if not retired and not (set(pending) & call_ids):
        return
    kept = {key: row for key, row in handles.items() if key not in retired}
    anchors = {key: at for key, at in dispatch_anchors(saved).items() if key not in call_ids}
    saved.update(messages=[msg_to_jsonable(m) for m in messages], child_dispatches=kept,
                 tool_dispatches=anchors)
    if saved.get("tool_dispatch") in call_ids:
        saved["tool_dispatch"] = None
    write_snapshot(checkpoint_path(state), saved)
    state._child_dispatches = kept
    state._tool_dispatches = anchors
    state.append_transcript("cancelled_dispatches_retired", owner=owner,
                            calls=sorted(key for key in call_ids if key), dispatches=sorted(retired))


async def reconcile_reentrant_calls(state, messages, *, turn: int):
    import asyncio

    from core.child_dispatch import checkpoint

    saved = checkpoint(state)
    lock = getattr(state, "_tool_recovery_lock", None)
    if lock is None:
        lock = state._tool_recovery_lock = asyncio.Lock()
    from core import child_dispatch, research_isolation
    async with lock:
        isolate = research_isolation.active(state) or bool(getattr(state, "_research_holds", None))
        if not isolate:
            state.hook_state.pop("_unconfirmed_tool_calls", None)
        try:
            if isolate:
                research_isolation.restore_pending(state, messages, turn=turn)
            restore_recorded_tool_results(state, messages, turn=turn, checkpoint=saved)
            if isolate:
                research_isolation.track_pending(state, messages)
            return await _reconcile_reentrant_calls(state, messages, turn=turn)
        finally:
            pending = unresolved_tool_calls(messages)
            if isolate:
                pending.update(research_isolation.held_names(state))
                pending.update(child_dispatch.unconfirmed_background(state))
            state.hook_state["_unconfirmed_tool_calls"] = pending


async def _reconcile_reentrant_calls(state, messages, *, turn: int):
    """Replay only shapes declared safe by their existing tool/adapter owner."""
    from core import tool_registry
    from core.agent_loop import _persist_messages_checkpoint

    from core import research_isolation
    pending = unresolved_tool_calls(messages)
    latest = {call.get("id"): call for message in messages for call in message.tool_calls or ()}
    for message in list(messages):
        for call in message.tool_calls or []:
            call_id = call.get("id")
            if call_id not in pending or call is not latest[call_id]:
                continue
            function = call.get("function") or {}
            definition = tool_registry.get_tool(function.get("name"))
            if definition is None:
                continue
            try:
                arguments = parse_tool_arguments(function.get("arguments"))
                from core.approvals import recover_result
                recovery = recover_result(state, call_id, function["name"], arguments)
                if recovery is None:
                    recovery = (
                        definition.interrupted_recovery(arguments, state=state, tool_call_id=call_id)
                        if callable(definition.interrupted_recovery) else None
                    )
                import inspect
                if inspect.isawaitable(recovery):
                    recovery = await recovery
                if isinstance(recovery, dict) and "result" in recovery:
                    # A child/adapter owner can recover a receipt directly from its
                    # existing durable facts without executing the original tool.
                    result = recovery["result"]
                    from core.approvals import record_recovered_result
                    record_recovered_result(state, call_id, function["name"], arguments, result)
                else:
                    if not (tool_registry.is_read_only(function["name"], arguments) or recovery is True):
                        continue
                    state.hook_state["_current_tool_call_id_being_executed"] = call_id
                    try:
                        _persist_messages_checkpoint(state, messages, turn=turn)
                        result = await tool_registry.execute(function["name"], state, **arguments)
                        if result.get("status") == "error":
                            raise UnconfirmedToolOutcome(
                                "Adapter could not reconcile the original operation: "
                                + json.dumps(result, ensure_ascii=False)
                            )
                    finally:
                        state.hook_state.pop("_current_tool_call_id_being_executed", None)
            except Exception as exc:
                state.append_transcript("tool_recovery_observation_failed", tool_call_id=call_id,
                                        error=f"{type(exc).__name__}: {exc}")
                continue
            actual = LLMMessage(role="tool", tool_call_id=call_id, name=function["name"],
                                content=json.dumps(result, ensure_ascii=False))
            updated = list(messages)
            _place_tool_receipt(updated, actual)
            if not tool_result_is_unconfirmed(result):
                research_isolation.release(state, call_id)
            state.append_transcript("tool_result_recovered", turn=turn, name=function["name"],
                                    tool_call_id=call_id, content=actual.content, recovered=True)
            render_context_change(state, messages, updated, turn=turn,
                                  source="adapter_operation_reconciled")
            _persist_messages_checkpoint(state, messages, turn=turn)
            if result.get("status") == "pause":
                return {"call": call, "result": result}


def conversation_workspace(state: State) -> str | None:
    """Only the orchestrator reuses its run directory across studies."""
    if getattr(state, "node_type", None) == "_orchestrator":
        return (getattr(state, "hook_state", None) or {}).get("_conversation_workspace") or None
    return None


def _conversation_root(state: State) -> Path:
    # Keep the worker lock and transcript session-wide. The model's snapshots,
    # tool receipts and compressed history all follow its current study.
    from shared.lib.filesystem import io_path

    # Apply Windows extended syntax before even checking for redirects. Every
    # snapshot, staging file and tool receipt inherits the same I/O namespace.
    root = io_path(state.root)
    if scope := conversation_workspace(state):
        relative = Path("contexts") / hashlib.sha256(scope.encode()).hexdigest()
        if (root / relative).resolve() != root.resolve() / relative:
            raise ValueError("Research conversation directory was redirected")
        return root / relative
    return root


def conversation_path(state: State) -> Path:
    return _conversation_root(state) / "conversation.json"


def msg_to_jsonable(m: LLMMessage) -> dict:
    """LLMMessage → JSON-able dict（None 字段去掉，避免噪音）。"""
    d: dict = {"role": m.role}
    if m.content is not None:
        d["content"] = m.content
    if m.tool_calls:
        d["tool_calls"] = m.tool_calls
    if m.tool_call_id:
        d["tool_call_id"] = m.tool_call_id
    if m.name:
        d["name"] = m.name
    if m.reasoning_content is not None:
        d["reasoning_content"] = m.reasoning_content
    if m.context_slot is not None:
        d["context_slot"] = m.context_slot
    d["origin"] = m.origin
    return d


def jsonable_to_msg(d: dict) -> LLMMessage:
    return LLMMessage(
        role=d["role"],
        content=d.get("content"),
        tool_calls=d.get("tool_calls"),
        tool_call_id=d.get("tool_call_id"),
        name=d.get("name"),
        reasoning_content=d.get("reasoning_content"),
        context_slot=d.get("context_slot"),
        # Missing legacy provenance is ambiguous, never inferred from text.
        origin=d.get("origin") or ("legacy_unknown" if d["role"] == "user" else None),
    )


def restore_messages(state, records: list[dict], *, through: str | None = None,
                     record_origins: bool = True) -> list[LLMMessage]:
    """The single persistence boundary for message decoding and legacy origin repair."""
    messages = _restore_resume_input_origins(state, [jsonable_to_msg(d) for d in records], through)
    if any(not d.get("origin") for d in records):
        return restore_message_origins(state, messages, through=through, record=record_origins)
    return messages  # a persisted unknown stays unknown; do not repeatedly rescan old evidence


def _restore_resume_input_origins(state, messages, through):
    """Legacy human answers need a control-plane resume receipt, not text guessing.

    A tool payload alone cannot assert caller authority. Match its call ID to a
    recorded loop_resume before using the runtime's typed answer-source fields.
    Unattributed old answers remain protected unknowns, never human quotations.
    """
    from dataclasses import replace
    from datetime import datetime

    candidates = {}
    out = list(messages)
    control_calls = {call.get("id") for message in messages for call in message.tool_calls or []
                     if (call.get("function") or {}).get("name") == "request_human_input"}
    for i, message in enumerate(messages):
        if message.role != "tool" or message.origin != "tool" or not message.tool_call_id:
            continue
        try:
            payload = json.loads(message.content or "")
        except (TypeError, ValueError):
            continue
        if (isinstance(payload, dict) and payload.get("status") == "success"
                and "response" in payload and "asked_by" in payload):
            candidates[message.tool_call_id] = (i, payload)
            if (message.tool_call_id in control_calls and not payload.get("automatic")
                    and payload.get("answered_by") != "auto"):
                out[i] = replace(message, origin="legacy_unknown")
    if not candidates:
        return messages
    path = getattr(state, "transcript_path", None)
    if path is None:
        root = getattr(state, "root", None)
        if root is None:
            return out
        path = Path(root) / "transcript.jsonl"
    if not path.exists():
        return out
    try:
        cutoff = datetime.fromisoformat(through.replace("Z", "+00:00")) if through else None
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if '"loop_resume"' not in line:
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                if (cutoff and event.get("at") and datetime.fromisoformat(
                        event["at"].replace("Z", "+00:00")) > cutoff):
                    continue
                if event.get("event") != "loop_resume":
                    continue
                found = candidates.get(event.get("pending_tool_call_id"))
                if not found:
                    continue
                index, payload = found
                if payload.get("automatic") or payload.get("answered_by") == "auto":
                    continue
                origin = "caller" if payload.get("answered_by") == "person" else "legacy_unknown"
                out[index] = replace(out[index], origin=origin)
    except (OSError, TypeError, ValueError):
        return out
    return out


def restore_message_origins(state, messages: list[LLMMessage], *, through: str | None = None,
                            record: bool = True) -> list[LLMMessage]:
    """Restore legacy user-message provenance from recorded append sequences.

    Seed snapshots align surviving messages; newly admitted seed entries remain
    unknown/caller-protected. Only actual framework injection events introduce
    framework authorship. Unmatched/contradictory legacy entries stay unknown.
    No text shape is an authority and no old checkpoint or log is rewritten.
    """
    if not any(m.origin == "legacy_unknown" for m in messages):
        return messages
    from collections import Counter, defaultdict
    from dataclasses import replace
    from datetime import datetime
    from difflib import SequenceMatcher

    from core.llm import framework_notice

    path = getattr(state, "transcript_path", Path(state.root) / "transcript.jsonl")
    if not path.exists():
        return messages

    def users(seq):
        return [m for m in seq if m.role == "user" and not m.tool_calls and not m.tool_call_id]

    def align(previous, current):
        out = list(current)
        old_counts = Counter(m.content for m in previous)
        new_counts = Counter(m.content for m in current)
        origins = defaultdict(set)
        for msg in previous:
            origins[msg.content].add(msg.origin)
        ambiguous = {text for text, sources in origins.items()
                     if len(sources) > 1 and new_counts[text] < old_counts[text]}
        matcher = SequenceMatcher(a=[m.content for m in previous],
                                  b=[m.content for m in current], autojunk=False)
        for i, j, size in matcher.get_matching_blocks():
            for offset in range(size):
                if (out[j + offset].origin == "legacy_unknown"
                        and out[j + offset].content not in ambiguous):
                    out[j + offset] = replace(out[j + offset], origin=previous[i + offset].origin)
        return out

    try:
        cutoff = datetime.fromisoformat(through.replace("Z", "+00:00")) if through else None
    except (AttributeError, TypeError, ValueError):
        return messages
    history, evidence_hash = [], hashlib.sha256()
    try:
        with path.open(encoding="utf-8") as log:
            for line in log:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                if cutoff and event.get("at"):
                    at = datetime.fromisoformat(event["at"].replace("Z", "+00:00"))
                    if at > cutoff:
                        break
                evidence_hash.update(line.encode("utf-8"))
                kind = event.get("event")
                if kind == "loop_seed":
                    admitted = users([jsonable_to_msg(d) for d in event.get("messages", [])])
                    history = align(history, admitted)
                    # A legacy seed can include a newly admitted caller copy of
                    # identical earlier framework text. Do not certify its tail
                    # from an earlier append with the same bytes.
                    if admitted and admitted[-1].origin == "legacy_unknown":
                        history[-1] = replace(history[-1], origin="legacy_unknown")
                elif kind == "hook_injection":
                    if "messages" in event:
                        history.extend(replace(m, origin="framework") if m.origin == "legacy_unknown" else m
                                       for m in users([jsonable_to_msg(d) for d in event["messages"]]))
                    else:
                        history.extend(LLMMessage(role="user", content=text, origin="framework")
                                       for role, text in zip(event.get("roles", []), event.get("contents", []))
                                       if role == "user")
                elif kind == "framework_notice_injected":
                    history.append(framework_notice(event["text"]))
                elif kind == "user_message_injected":
                    history.extend(framework_notice(text) for text in event.get("notice_texts", []))
    except (OSError, ValueError, TypeError, KeyError):
        return messages  # unavailable evidence cannot turn unknown text into framework authority
    restored_users = iter(align(history, users(messages)))
    out = [next(restored_users) if m.role == "user" and not m.tool_calls and not m.tool_call_id else m
           for m in messages]
    if record and hasattr(state, "append_transcript"):
        state.append_transcript("message_origins_restored", through=through,
            evidence_sha256=evidence_hash.hexdigest(),
            framework_indices=[i for i, (old, new) in enumerate(zip(messages, out))
                               if old.origin == "legacy_unknown" and new.origin == "framework"],
            unknown_indices=[i for i, m in enumerate(out) if m.origin == "legacy_unknown"])
    return out


def apply_context_patch(messages: list[LLMMessage], splices: list[dict]) -> list[LLMMessage]:
    """Apply a recorded rendering delta. Runtime and transcript replay share it."""
    out = list(messages)
    for splice in splices:  # descending offsets, measured before the change
        start = splice["start"]
        out[start:start + splice["delete"]] = [jsonable_to_msg(d) for d in splice["messages"]]
    return out


def render_context_change(state, messages: list[LLMMessage], updated: list[LLMMessage],
                          *, turn: int, source: str) -> None:
    """Record only changed spans, then apply the same delta used by a replayer.

    This is a journal of a view change, not another source of task/state truth.
    Deletion, empty snapshots and rollback must be replayable too, even when no
    hook message is appended. Original transcript records remain untouched.
    """
    # Adjacent turns usually replace one projection. Do not encode and diff the
    # entire (potentially very large) prefix or suffix just to remove one slot.
    start = 0
    limit = min(len(messages), len(updated))
    while start < limit and messages[start] is updated[start]:
        start += 1
    if start == len(messages) == len(updated):
        return
    suffix = 0
    while suffix < limit - start and messages[-1-suffix] is updated[-1-suffix]:
        suffix += 1
    before, after = ([msg_to_jsonable(m) for m in seq[start:len(seq)-suffix]]
                     for seq in (messages, updated))
    if not before or not after:
        splices = [{"start": start, "delete": len(before), "messages": after}]
    else:
        from difflib import SequenceMatcher

        def keys(records):
            return [json.dumps(d, sort_keys=True, ensure_ascii=False) for d in records]

        matcher = SequenceMatcher(a=keys(before), b=keys(after), autojunk=False)
        splices = [{"start": start + i, "delete": j - i, "messages": after[k:l]}
                   for tag, i, j, k, l in reversed(matcher.get_opcodes()) if tag != "equal"]
    if splices:
        state.append_transcript("context_rendered", turn=turn, source=source, splices=splices)
        messages[:] = apply_context_patch(messages, splices)
        # The live-result index is a projection too. Reconcile it at the view
        # commit boundary, including after compaction, restoration and rollback.
        # Waiting for next turn's eviction leaves lookup pointing at absent data.
        from .context_view import get
        if (view := get(state)) is not None:
            view.sync(messages)


def _drop_unjsonable(d: dict) -> dict:
    """hook_state 里可能塞了不可 json 的对象（如 set / asyncio primitives）。粗略过滤。

    注意探测时**不能**给 json.dumps 传 default=str（chat.py 旧实现的隐藏 bug）：
    default=str 让 set 之类也"序列化成功"，过滤器变成永不过滤——set 被静默
    字符串化存盘（"{1, 2, 3}"），重载后类型损坏。
    """
    out = {}
    for k, v in d.items():
        try:
            json.dumps(v)
            out[k] = v
        except (TypeError, ValueError):
            continue
    return out


def state_snapshot(state: State) -> dict:
    """One state format for turn checkpoints and completed conversations."""
    return {
        "run_id": state.run_id,
        "node_type": state.node_type,
        "tenant_id": state.tenant_id,
        "project_id": state.project_id,
        "session_id": state.session_id,
        "platform_run_id": getattr(state, "platform_run_id", None),
        "tokens_used": state.tokens_used,
        "tool_calls_made": state.tool_calls_made,
        "scratchpad": state.scratchpad,
        "scratchpad_revision": state.scratchpad_revision,
        "scratchpad_revised_turn": state.scratchpad_revised_turn,
        **({"research_holds": state._research_holds} if getattr(state, "_research_holds", None) else {}),
        "hook_state": {key: value for key, value in _drop_unjsonable(state.hook_state).items()
                       if key != "_current_tool_call_id_being_executed"},
    }


def restore_snapshot(state, data: dict) -> None:
    for key in ("tokens_used", "tool_calls_made", "scratchpad_revision", "scratchpad_revised_turn"):
        if key in data:
            setattr(state, key, int(data[key] or 0))
    if "scratchpad" in data:
        state.scratchpad = data["scratchpad"] if isinstance(data["scratchpad"], str) else ""
    from core.naming import canonical_node_fields

    state._research_holds = data.get("research_holds") or {}
    from core.task_constraints import restore_limits

    hooks = canonical_node_fields(data.get("hook_state") or {})
    restore_limits(state, hooks)
    state.hook_state.update(hooks)


def save_conversation(state: State, messages: list[LLMMessage]) -> None:
    write_snapshot(conversation_path(state), {
        **state_snapshot(state), "messages": [msg_to_jsonable(m) for m in messages],
    })


def checkpoint_path(state: State) -> Path:
    """agent_loop 每 turn 末写的那份（core/agent_loop._persist_messages_checkpoint）。"""
    return _conversation_root(state) / "messages_checkpoint.json"


def _load_checkpoint_messages(state: State, *, record_origins: bool = True) -> list[LLMMessage] | None:
    """Read messages and, when requested, their matching saved state."""
    path = checkpoint_path(state)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    msgs = data.get("messages") if isinstance(data, dict) else data
    if not isinstance(msgs, list) or not msgs:
        return None
    if record_origins and isinstance(data, dict):
        restore_snapshot(state, data)
    return restore_messages(state, [m for m in msgs if isinstance(m, dict)],
                            through=data.get("written_at") if isinstance(data, dict) else None,
                            record_origins=record_origins)


def load_conversation(state: State, *, restore_state: bool = True) -> list[LLMMessage] | None:
    """Load the newer atomic snapshot; legacy message-only checkpoints remain readable.

    Turn checkpoints and conversation snapshots share their state format.
    Standby readers request messages only and never replace a live worker's
    counters, pending interjections or scratchpad. A damaged file can fall back
    to the other saved snapshot.
    """
    if restore_state:
        from core.cancellation import restore
        restore(state)
    path = conversation_path(state)
    cp_path = checkpoint_path(state)
    conv_mtime = path.stat().st_mtime if path.exists() else -1.0
    cp_mtime = cp_path.stat().st_mtime if cp_path.exists() else -1.0

    if cp_mtime > conv_mtime:
        msgs = _load_checkpoint_messages(state, record_origins=restore_state)
        if msgs:
            if restore_state:
                state.hook_state["_resumed_from_turn_checkpoint"] = True
            return msgs
        # checkpoint 读不出来就退回 conversation.json，不是直接放弃

    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        # conversation.json 损坏时 checkpoint 是唯一活路 —— 别让一个坏文件
        # 把好的那份也一起埋了
        msgs = _load_checkpoint_messages(state, record_origins=restore_state)
        if msgs and restore_state:
            state.hook_state["_resumed_from_turn_checkpoint"] = True
        return msgs

    if isinstance(data, list):
        # 旧 dogfood 格式：裸 messages 数组，无元数据。
        return restore_messages(state, [m for m in data if isinstance(m, dict)], record_origins=restore_state)

    if not isinstance(data, dict):
        return None

    # Standby reads must not restore an older hook_state over a live worker's
    # pending interjections, counters or scratchpad.
    if not restore_state:
        return restore_messages(state, data.get("messages", []), through=data.get("written_at"),
                                record_origins=restore_state)

    restore_snapshot(state, data)
    from core.cancellation import restore
    restore(state)
    return restore_messages(state, data.get("messages", []), through=data.get("written_at"),
                            record_origins=restore_state)
