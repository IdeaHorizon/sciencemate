"""Exercise the same settled receipt and observation tool used by a running worker."""
import asyncio
from types import SimpleNamespace

from core.coordinator_turn import record
from shared.tools.library.runtime_control import _runtime_control


def settle(state, *, observation=None, seconds=None, cause="model_finished", delivery=True):
    state.hook_state.pop("scheduled_observation", None)
    state.hook_state.pop("continuous_check_in_s", None)
    if observation is not None:
        asyncio.run(_runtime_control(state=state, action="observe_later",
                                    external=observation, check_in_seconds=seconds))
    return record(state, SimpleNamespace(status="completed", terminal_cause=cause,
                                         tool_calls=[{"name": "run_node"}] if delivery else []))
