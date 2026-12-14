"""Short-lived context shared by the tools in one assistant response."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .llm import ModelRequestBinding


@dataclass
class ToolRequest:
    # Never persist this object in hook_state, tool arguments or the transcript.
    binding: ModelRequestBinding | None = field(default=None, repr=False)
    reservations: dict[str, set[str]] = field(default_factory=dict)

    async def execute(self, name, state, arguments):
        from . import tool_registry

        definition = tool_registry.get_tool(name)
        request = (
            self
            if getattr(definition, "uses_request_model", False)
            else ToolRequest(reservations=self.reservations)
        )
        token = _active.set(request)
        try:
            return await tool_registry.execute(name, state, **arguments)
        finally:
            _active.reset(token)


_active: ContextVar[ToolRequest | None] = ContextVar("tool_request", default=None)


def current_binding() -> ModelRequestBinding | None:
    request = _active.get()
    return request.binding if request else None


def reserved_keys(state, key: str) -> set[str]:
    """Account for siblings in this batch without charging an undelivered result."""
    seen = set(state.hook_state.get(key, ())) if state else set()
    if request := _active.get():
        seen.update(request.reservations.get(key, ()))
    return seen


def reserve_keys(state, key: str, keys: set[str]) -> None:
    if request := _active.get():
        request.reservations.setdefault(key, set()).update(keys)
    elif state:
        # Direct callers receive the entire unprojected result synchronously.
        state.hook_state[key] = sorted(keys)
