"""Project calculation records shared between the native writer, analyst and reviewer."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re


def project_manifests(state):
    if not getattr(state, "project_worktree", None):
        return {}
    root = Path(state.project_worktree).resolve()
    directory = root / "paper/analysis/measurements"
    if directory.resolve() != directory:
        return {}
    return {path.parent.name: path for path in sorted(directory.glob("*/build.json"))
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,47}", path.parent.name)
            and path.resolve() == path and path.is_file()}


def observed_builds(state):
    """A published recipe alone cannot establish that a native worker executed it."""
    receipts = dict(state.hook_state.get("measurement_builds") or {})
    manifests = project_manifests(state)
    if not manifests:
        return receipts
    root = Path(state.project_worktree).resolve()
    runs = root / ".research/runtime/runs"
    if runs.resolve() != runs or not runs.is_dir():
        return receipts
    # The common case is an author reopening its own products. Examine another
    # worker only if an on-disk recipe has no matching execution in this reader.
    hashes = {}
    scope = (str(root), *(getattr(state, key, None) for key in ("tenant_id", "project_id", "session_id")))
    prior = getattr(state, "_project_measurement_receipts", {})
    for group, path in manifests.items():
        try:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            continue
        if receipts.get(group, {}).get("build_sha256") == digest:
            continue
        if known := prior.get((scope, group, digest)):
            receipts[group] = known
        else:
            hashes[group] = digest
    if not hashes:
        return receipts
    state._project_measurement_receipts = prior
    # Cache only the scientific receipts, never another worker's conversation.
    cache = getattr(state, "_project_measurement_checkpoints", {})
    state._project_measurement_checkpoints = cache
    for checkpoint in runs.glob("*/messages_checkpoint.json"):
        if checkpoint.resolve() != checkpoint or not checkpoint.is_file():
            continue
        try:
            stat = checkpoint.stat()
            stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            old, builds = cache.get(checkpoint, (None, {}))
            if old != stamp:
                data = json.loads(checkpoint.read_bytes())
                matches = (data.get("node_type") in {"research", "writing"}
                           and data.get("run_id") == checkpoint.parent.name
                           and all(data.get(key) == getattr(state, key, None)
                                   for key in ("tenant_id", "project_id", "session_id")))
                builds = (data.get("hook_state") or {}).get("measurement_builds", {}) if matches else {}
                cache[checkpoint] = stamp, builds
            for group, receipt in builds.items():
                path = manifests.get(group)
                if group not in hashes or receipt.get("manifest") != path.relative_to(root).as_posix():
                    continue
                if receipt.get("build_sha256") == hashes[group]:
                    receipts[group] = {**receipt, "observed_by_run": checkpoint.parent.name}
                    prior[scope, group, hashes[group]] = receipts[group]
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return receipts


def calculation_index(state):
    """Give each role the same locations to open, with the origin of the observation."""
    observed = observed_builds(state)
    root = getattr(state, "project_worktree", None)
    index = {}
    for group, manifest in project_manifests(state).items():
        row = index[group] = {"manifest": manifest.relative_to(Path(root).resolve()).as_posix()}
        receipt = observed.get(group)
        if receipt:
            inputs = receipt["inputs"]
            row.update(producer=receipt["program"], build_sha256=receipt["build_sha256"],
                       observed_by_run=receipt.get("observed_by_run", state.run_id),
                       results=manifest.with_name("results.json").relative_to(Path(root).resolve()).as_posix(),
                       inputs=inputs[:8], input_count=len(inputs))
        else:
            row["observed_by_run"] = None
    return index
