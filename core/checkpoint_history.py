"""Content versions and redacted JSON segments for a single agent's recovery file."""
from __future__ import annotations

import hashlib
import json
import marshal
import sys
from collections.abc import Hashable
from itertools import islice

from core.secrets import is_password_key, redact, secret_values

BLOCK_SIZE = 64
BlockVersions = tuple[Hashable, ...]


def _fingerprint(value) -> Hashable:
    # Only an in-process change detector. Binary primitives avoid escaping
    # unchanged strings as JSON. Never persist or deserialize this buffer.
    try:
        raw = marshal.dumps(value, 4)
    except (ValueError, TypeError):
        # Distinct Python values can have identical JSON (e.g. Enum keys).
        # A fresh token forces a miss for any unsupported type.
        return object()
    return hashlib.sha256(raw).digest()


def message_blocks(records: list[dict]) -> BlockVersions:
    """Cover nested tool arguments and image parts, even after in-place edits."""
    return tuple(_fingerprint(records[i:i + BLOCK_SIZE]) for i in range(0, len(records), BLOCK_SIZE))


class CheckpointHistory:
    """Only keep sanitized segments from the latest generation, within a byte budget."""

    _CACHE_BYTES = 8 * 1024 * 1024

    def __init__(self) -> None:
        self._blocks: dict[Hashable, str] = {}
        self._scope: Hashable | None = None

    def segments(self, payload, blocks=None):
        secrets = secret_values()
        scope = _fingerprint(secrets)
        previous = self._blocks if scope == self._scope else {}
        current = {}
        remaining = self._CACHE_BYTES

        def encode(value, key):
            nonlocal remaining
            text = previous.get(key)
            if text is None:
                text = json.dumps(redact(value, secrets=secrets), ensure_ascii=False)
            size = sys.getsizeof(text)
            if size <= remaining and key not in current:
                current[key] = text
                remaining -= size
            return text

        # Keep the stable prefix at a fixed offset even when counters or dispatch
        # anchors change. All fields are ordinary JSON, readable without the cache.
        metadata = payload.copy()
        records = metadata.pop("messages")
        if blocks is None:
            blocks = message_blocks(records)
        yield '{"messages": ['
        for index, key in enumerate(blocks):
            if index:
                yield ", "
            start = index * BLOCK_SIZE
            yield encode(records[start:start + BLOCK_SIZE], key)[1:-1]
        yield "]"
        if isinstance(metadata.get("hook_state"), dict):
            yield ', "hook_state": '
            yield _hook_json(metadata.pop("hook_state"), encode)
        if metadata:
            yield ", "
            yield json.dumps(redact(metadata, secrets=secrets), ensure_ascii=False)[1:-1]
        yield "}"
        self._scope, self._blocks = scope, current


def _hook_json(mapping, encode, *, root=True):
    """Page growing ledgers, including nested receipt maps. Preserve order and
    redact whole password fields before considering their children."""
    # The root contains independently growing ledgers. Splitting it before
    # those ledgers would make each page depend on every entry of a child.
    if not root and len(mapping) > BLOCK_SIZE:
        items = iter(mapping.items())
        parts = []
        while page := dict(islice(items, BLOCK_SIZE)):
            parts.append(encode(page, _fingerprint(page))[1:-1])
        return "{" + ", ".join(parts) + "}"

    parts = []
    group = {}
    for key, value in mapping.items():
        if (isinstance(key, str) and not is_password_key(key) and isinstance(value, dict)
                and (len(value) > BLOCK_SIZE or any(isinstance(v, dict) and len(v) > BLOCK_SIZE
                                                   for v in value.values()))):
            if group:
                parts.append(encode(group, _fingerprint(group))[1:-1])
                group = {}
            parts.append(json.dumps(key, ensure_ascii=False) + ": " + _hook_json(value, encode, root=False))
        else:
            group[key] = value
    if not parts:
        return encode(mapping, _fingerprint(mapping))
    if group:
        parts.append(encode(group, _fingerprint(group))[1:-1])
    return "{" + ", ".join(parts) + "}"
