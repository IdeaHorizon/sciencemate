"""Locate node resume facts in the existing append-only transcript.

The checkpoint carries byte offsets, never a second copy of an instruction.
A missing or stale cursor costs one scan. Both consumers re-read their events
from the run log and apply their own identity and delivery checks.
"""
from __future__ import annotations

import hashlib
import json
import os
from typing import BinaryIO

_CURSOR = "_node_event_offsets"
_INPUT = "resumed_node_inputs"
_FORWARD = "research_message_forwarded"


def _boundary(stream: BinaryIO, end: int) -> str:
    """Detect truncation followed by regrowth across a restart."""
    size = min(end, 256)
    stream.seek(end - size)
    return hashlib.sha256(stream.read(size)).hexdigest()


def _event(line: bytes) -> dict:
    try:
        value = json.loads(line)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _offsets(state, stream: BinaryIO) -> dict:
    stat = os.fstat(stream.fileno())
    identity = [state.run_id, stat.st_dev, stat.st_ino]
    saved = state.hook_state.get(_CURSOR)
    end = saved.get("end") if isinstance(saved, dict) else None
    if (isinstance(end, int) and 0 <= end <= stat.st_size and saved.get("file") == identity
            and (end < stat.st_size or saved.get("mtime") == stat.st_mtime_ns)
            and saved.get("boundary") == _boundary(stream, end)):
        if end == stat.st_size:
            return saved
        index = {**saved, "forwarded": list(saved["forwarded"])}
    else:
        end = 0
        index = {"file": identity, "forwarded": []}
    stream.seek(end)
    while end < stat.st_size:
        line = stream.readline(stat.st_size - end)
        if not line.endswith(b"\n"):
            break  # The next append may complete this record.
        # State.append_transcript writes event first. Also handle legacy logs
        # with different ordering without parsing every unrelated tool body.
        if b'"resumed_node_inputs"' in line or b'"research_message_forwarded"' in line:
            row = _event(line)
            if row.get("event") == _INPUT and row.get("keys") and row.get("digest"):
                index["input"] = end
            elif row.get("event") == _FORWARD:
                index["forwarded"].append(end)
        end += len(line)
    index.update(end=end, mtime=stat.st_mtime_ns, boundary=_boundary(stream, end))
    state.hook_state[_CURSOR] = index
    return index


def previous_input_digest(state):
    if not state.transcript_path.is_file():
        return None
    with state.transcript_path.open("rb") as stream:
        offset = _offsets(state, stream).get("input")
        if offset is not None:
            stream.seek(offset)
            row = _event(stream.readline())
            if row.get("event") == _INPUT and row.get("keys"):
                return row.get("digest")
    return None


def forwarded_messages(state):
    if not state.transcript_path.is_file():
        return
    with state.transcript_path.open("rb") as stream:
        for offset in _offsets(state, stream)["forwarded"]:
            stream.seek(offset)
            row = _event(stream.readline())
            if row.get("event") == _FORWARD:
                yield row
