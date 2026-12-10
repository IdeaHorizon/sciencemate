"""Execution ownership and interruption shared by every frontend and operation.

One execution owns its children and one cancellation event. Cancellation is
monotonic; new user work gets a new execution, never a cleared cancellation flag.
Operations are joined before interruption is reported, including their cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import uuid4

T = TypeVar("T")
_CURRENT: ContextVar[Execution | None] = ContextVar("harness_execution", default=None)


class RunCancelled(BaseException):
    """Control flow outside ordinary error/retry handlers."""

    def __init__(self, where: str, signal: dict | None = None) -> None:
        self.where = where
        self.signal = dict(signal or {})
        super().__init__(f"{self.signal.get('reason') or 'execution interrupted'} ({where})")


class ExecutionCleanupError(RuntimeError):
    """Owned cleanup failed; the owner must expose failure rather than stopped."""


class Execution:
    def __init__(self, execution_id: str | None = None) -> None:
        self.id = execution_id or uuid4().hex
        self._loop = None
        self.event = asyncio.Event()
        self._children_changed = asyncio.Event()
        self.signal: dict | None = None
        self.started = False
        self.owner_state: Any = None
        self._outcome: str | None = None
        self.parent: Execution | None = None
        self.children: set[Execution] = set()
        self.tasks: set[asyncio.Task] = set()
        self.cleanup_errors: list[BaseException] = []
        self._record: Callable[[], None] | None = None

    def bind_loop(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._loop is loop:
            return
        if self._loop is not None:
            if not self._loop.is_closed() or self.pending_tasks:
                raise RuntimeError("execution still belongs to another live event loop")
            # A library caller may reopen durable State with asyncio.run again.
            # Transfer the settled wait primitives; interruption remains monotonic.
            self.event = asyncio.Event()
            if self.signal:
                self.event.set()
            self._children_changed = asyncio.Event()
        self._loop = loop
        for child in self.children:
            child.bind_loop()

    @property
    def ended(self) -> str | None:
        if self._outcome is None or self.children or self.tasks:
            return None
        if self.cleanup_errors:
            return "failed"
        return "cancelled" if self.signal and self._outcome == "completed" else self._outcome

    def attach(self, parent: Execution) -> None:
        if self.contains(parent):
            raise ValueError("execution ownership cannot contain a cycle")
        if self.parent is parent:
            return
        if self.parent is not None:
            previous = self.parent
            previous.children.discard(self)
            previous._children_changed.set()
            previous._settle()
        self.parent = parent
        parent.children.add(self)
        if parent.signal:
            self.interrupt(parent.signal)

    def contains(self, other: Execution) -> bool:
        while other is not None:
            if other is self:
                return True
            other = other.parent
        return False

    def interrupt(self, signal: dict) -> bool:
        if self.ended is not None or self.signal is not None:
            return False
        signal = dict(signal)
        signal.setdefault("requested_at", datetime.now(UTC).isoformat())
        changed = []

        def propagate(execution: Execution) -> None:
            if execution.ended is not None or execution.signal is not None:
                return
            execution.signal = dict(signal)
            execution.event.set()
            changed.append(execution)
            for child in tuple(execution.children):
                propagate(child)

        propagate(self)
        # Signal the entire tree even if a recorder fails. Persist the root
        # first so a crash cannot lose its owner's interruption intent.
        for execution in changed:
            if execution._record is not None:
                execution._record()
        return True

    def create_task(self, awaitable: Awaitable[T], *, name: str | None = None) -> asyncio.Task[T]:
        """Register ownership before the child coroutine gets its first turn."""
        if self.ended is not None:
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise RuntimeError("cannot start work in a settled execution")

        async def invoke() -> T:
            token = _CURRENT.set(self)
            try:
                return await awaitable
            finally:
                _CURRENT.reset(token)

        self.bind_loop()
        task = asyncio.create_task(invoke(), name=name)
        self.tasks.add(task)

        def settled(task: asyncio.Task) -> None:
            # Task cancellation before invoke's first turn must also close the
            # supplied coroutine rather than leave it unawaited.
            if hasattr(awaitable, "close"):
                awaitable.close()
            self._task_done(task)

        task.add_done_callback(settled)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        if not task.cancelled():
            error = task.exception()
            if self.signal and isinstance(error, Exception):
                self.cleanup_errors.append(error)
        self._children_changed.set()
        self._settle()

    @property
    def pending_tasks(self) -> set[asyncio.Task]:
        tasks = {task for task in self.tasks if not task.done()}
        for child in tuple(self.children):
            tasks.update(child.pending_tasks)
        return tasks

    def finish(self, status: str) -> None:
        if status != "paused":
            self._outcome = status
            self._settle()

    def _settle(self) -> None:
        if self.ended is not None and self.parent is not None:
            parent, self.parent = self.parent, None
            parent.children.discard(self)
            parent.cleanup_errors.extend(self.cleanup_errors)
            parent._children_changed.set()
            parent._settle()
        if self._record is not None:
            self._record()

    async def join_children(self) -> None:
        """No terminal receipt may precede the settlement of owned children."""
        while self.children or self.tasks:
            self._children_changed.clear()
            if self.children or self.tasks:
                await self._children_changed.wait()
        if self.cleanup_errors:
            raise ExecutionCleanupError(
                "execution cleanup failed: "
                + "; ".join(str(error) for error in self.cleanup_errors)
            )

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "interruption": self.signal,
            "outcome": self._outcome,
            "children": [child.id for child in self.children],
            "tasks": len(self.tasks),
            "cleanup_errors": [str(error) for error in self.cleanup_errors],
            "ended": self.ended,
        }


def execution_for(state: Any) -> Execution:
    if state is None:
        execution = _CURRENT.get() or Execution()
        execution.bind_loop()
        return execution
    execution = getattr(state, "execution", None)
    if execution is None:
        execution = Execution()
        state.execution = execution
    execution.owner_state = state
    execution.bind_loop()
    return execution


def current_state():
    execution = _CURRENT.get()
    return execution.owner_state if execution else None


def begin(state: Any, execution_id: str | None = None, *, resume: bool = False) -> Execution:
    old = execution_for(state)
    if old.started and old.ended is None:
        if resume or execution_id is None or execution_id == old.id:
            return old
        raise RuntimeError("the previous execution has not settled")
    execution = Execution(execution_id)
    execution.started = True
    state.execution = execution
    execution.owner_state = state

    def record() -> None:
        import json
        from pathlib import Path

        path = Path(state.root) / "execution.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(execution.snapshot()), encoding="utf-8")
        tmp.replace(path)

    execution._record = record
    record()
    return execution


def restore(state: Any) -> None:
    import json
    from pathlib import Path

    path = Path(state.root) / "execution.json"
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    execution = Execution(str(data["id"]))
    execution._outcome = data.get("ended")
    if isinstance(data.get("interruption"), dict):
        execution.signal = dict(data["interruption"])
        execution.event.set()
    # A dead process is never resurrected. Explicit user work starts a new
    # execution against the same durable conversation and workspace.
    state.execution = execution
    execution.owner_state = state
    if execution.signal:
        state.hook_state["continuous_loop"] = False
        state.hook_state["continuous_phase"] = "stopped"


def request(state: Any, *, reason: str, requested_by: str) -> bool:
    execution = execution_for(state)
    changed = execution.interrupt({"reason": reason, "requested_by": requested_by})
    if changed:
        state.append_transcript(
            "execution_interrupt_requested", execution_id=execution.id, **execution.signal
        )
    return changed


def signal_for(state: Any) -> dict | None:
    signal = execution_for(state).signal
    return dict(signal) if signal else None


def current_signal() -> dict | None:
    execution = _CURRENT.get()
    return dict(execution.signal) if execution and execution.signal else None


@contextlib.contextmanager
def bind_run(state: Any) -> Iterator[None]:
    execution = execution_for(state)
    if execution.ended is not None and execution.signal is None:
        execution = begin(state)
    execution.started = True
    token = _CURRENT.set(execution)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def check(where: str) -> None:
    signal = current_signal()
    if signal:
        raise RunCancelled(where, signal)


async def cancel_and_join(task: asyncio.Future) -> None:
    """Cancel owned work and wait until its resource cleanup has completed."""
    if not task.done() and not (isinstance(task, asyncio.Task) and task.cancelling()):
        task.cancel()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Another enclosing owner may also be unwinding. It cannot cut
            # short this operation's resource cleanup.
            continue
        except RunCancelled:
            break
    if not task.cancelled():
        try:
            task.result()
        except (RunCancelled, asyncio.CancelledError):
            pass


async def run(awaitable: Awaitable[T], *, where: str, state: Any = None) -> T:
    """Race work against its owner; join cleanup before reporting interruption."""
    execution = execution_for(state) if state is not None else _CURRENT.get()
    if execution is None:
        return await awaitable
    # Library callers may execute a tool without a session/worker owner (for
    # example repeated synchronous invocations with separate asyncio.run calls).
    # Each such operation owns a fresh execution; nested calls inherit it.
    owns_execution = (
        state is not None
        and _CURRENT.get() is not execution
        and (not execution.started or execution.ended is not None)
        and not execution.children
        and not execution.tasks
        and execution.signal is None
    )
    if owns_execution:
        execution = Execution()
        execution.started = True
        state.execution = execution
    if state is not None:
        execution.owner_state = state
    if execution.signal:
        if hasattr(awaitable, "close"):
            awaitable.close()
        elif asyncio.isfuture(awaitable):
            await cancel_and_join(awaitable)
        raise RunCancelled(where, execution.signal)

    async def invoke():
        token = _CURRENT.set(execution)
        try:
            return await awaitable
        finally:
            _CURRENT.reset(token)

    call = asyncio.create_task(invoke())
    stopped = asyncio.create_task(execution.event.wait())
    try:
        done, _ = await asyncio.wait({call, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if call in done:
            return call.result()
        await cancel_and_join(call)
        raise RunCancelled(where, execution.signal)
    finally:
        stopped.cancel()
        if not call.done():
            await cancel_and_join(call)
        with contextlib.suppress(asyncio.CancelledError):
            await stopped
        if owns_execution:
            failed = call.cancelled() or (call.done() and call.exception() is not None)
            result = call.result() if not failed else None
            waiting = isinstance(result, dict) and result.get("status") in {"pause", "paused"}
            execution.finish(
                "cancelled"
                if execution.signal
                else "failed"
                if failed
                else "paused"
                if waiting
                else "completed"
            )


def cancellable(fn):
    @functools.wraps(fn)
    async def wrapped(*args, **kwargs):
        return await run(fn(*args, **kwargs), where=fn.__qualname__)

    return wrapped
