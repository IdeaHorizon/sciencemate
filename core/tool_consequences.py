"""Current workspace observations are separate from durable operation receipts."""
def take_workspace_consequences(state):
    return state.hook_state.pop("_pending_workspace_consequences", [])
