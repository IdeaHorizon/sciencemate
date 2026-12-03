"""Choose one persistent conversational owner, without a model rewrite/handoff.

The framework's declared entry applies to fresh sessions. Existing sessions keep
their original role and context; source upgrades never silently recast a live
coordinator as a scientific author. CLI and App use the same selection.
"""
import json
from pathlib import Path
from core.conversation_store import write_snapshot
from shared.lib.filelock import exclusive

_DECLARATION = Path(__file__).with_suffix(".json")

def session_node_type(root: Path, *, project_workspace_present: bool = True) -> str:
    marker = root / "session_entry.json"
    with exclusive(root / ".session-entry.lock"):
        if marker.exists():
            node = json.loads(marker.read_text())["node_type"]
        else:
            # A pre-existing conversation predates this declaration mechanism.
            # Keep its established control-plane identity rather than migrate
            # its checkpoint, pending children or scientific responsibility.
            if any((root / name).exists() for name in (
                    "conversation.json", "messages.json", "messages.checkpoint.json", "transcript.jsonl")):
                node = "_orchestrator"
            elif project_workspace_present and _DECLARATION.exists():
                node = json.loads(_DECLARATION.read_text())["node_type"]
            else:
                node = "_orchestrator"
            if node not in {"_orchestrator", "research"}:
                raise ValueError("Unsupported conversational entry node")
            write_snapshot(marker, {"node_type": node, "role_identity_is_persistent": True})
        if node not in {"_orchestrator", "research"}:
            raise ValueError("Invalid persisted conversational entry node")
        return node
