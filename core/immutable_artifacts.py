"""Immutable scientific subjects in the ordinary artifact store.

Mutable documents have versions. An observation/review subject instead names
one actual body and its binding metadata. Human labels and arbitrarily long
session IDs cannot decide or alias that identity.
"""
from __future__ import annotations

import hashlib
import json
import re

from core.ledger import sha256_text


def save_snapshot(state, artifact_type: str, namespace: str, content: str, *, metadata: dict) -> dict:
    binding = {"schema_version": 1, "namespace": namespace,
               "artifact_type": artifact_type, "producer_run_id": state.run_id,
               "producer_node_type": state.node_type,
               "content_hash": sha256_text(content), "metadata": metadata}
    identity = hashlib.sha256(json.dumps(binding, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode()).hexdigest()
    label = re.sub(r"[^A-Za-z0-9_-]+", "-", namespace).strip("-")[:16] or "snapshot"
    name = f"{label}_{identity[:32]}"  # below State's 60-character display-name limit
    artifact_id = f"{artifact_type}__{name}"
    # Identity belongs in the host allocation, not an extra model-facing status
    # label that might be mistaken for a scientific credential.
    saved_metadata = dict(metadata)
    head = state.artifact_head(artifact_id)
    if head is not None:
        existing = state.read_artifact(artifact_id)
        if (not existing or existing.get("content_hash") != sha256_text(existing.get("content") or "")
                or existing.get("content_hash") != binding["content_hash"]
                or existing.get("metadata") != saved_metadata):
            raise ValueError("Immutable artifact snapshot bytes or binding changed")
        return {**existing, "id": artifact_id}
    return state.save_artifact(artifact_type, name, content, metadata=saved_metadata)
