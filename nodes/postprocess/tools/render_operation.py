"""Immutable render preparation owned by a normal Core tool invocation.

Core alone owns approval, claims and resume. This owner checkpoint stores the
actual compilation bytes before the first nested execution, including across a
process restart. It introduces no approval phase, retry, or execution authority.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from shared.lib.filesystem import io_path


def _path(state: Any, key: str) -> Path:
    return io_path(Path(state.root) / "figure_preparations" / f"{key}.json")


def preparation(state: Any) -> tuple[str | None, dict | None]:
    from core.approvals import current_operation

    operation = current_operation(state)
    if operation is None:
        return None, None
    key = hashlib.sha256(json.dumps(operation, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()
    path = _path(state, key)
    if not path.is_file():
        return key, None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("operation") != operation:
        raise ValueError("Prepared figure does not belong to this Core invocation")
    return key, payload["prepared"]


def save_preparation(state: Any, key: str | None, payload: dict) -> None:
    if key is None:
        return
    from core.approvals import current_operation
    from core.conversation_store import write_snapshot

    path = _path(state, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_snapshot(path, {"operation": current_operation(state), "prepared": payload})
