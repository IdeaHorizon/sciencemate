"""A revision-bound draft. Source names are mapping keys, never filesystem paths."""

from __future__ import annotations


def assignment(state):
    packet = (state.hook_state.get("node_inputs") or {}).get("editing")
    if state.node_type != "editor" or not isinstance(packet, dict):
        return None
    if "publication" in packet and not isinstance(packet["publication"], dict):
        return None
    files = packet.get("files")
    entry = packet.get("entry")
    if not isinstance(files, dict) or not isinstance(entry, str) or entry not in files:
        return None
    if not isinstance(packet.get("revision"), str) or not packet["revision"]:
        return None
    if packet.get("mode") not in ("copyedit", "substantive", "developmental"):
        return None
    return packet


def page(files, offset, limit):
    """Cursor counts source characters only, independent of JSON escaping."""
    start = 0
    parts = []
    for name, text in files.items():
        end = start + len(text)
        if start < offset + limit and offset < end:
            parts.append(
                {
                    "path": name,
                    "offset": max(0, offset - start),
                    "text": text[max(0, offset - start) : offset + limit - start],
                }
            )
        start = end
    return {"parts": parts, "next_offset": offset + limit if offset + limit < start else None}


def manuscript(packet):
    entry = packet["entry"]
    return {entry: packet["files"][entry], **packet["files"]}
