"""Small, read-only material comparisons for scheduling, never a verdict.

Keep the original byte pins in the ledger/receipt. Only the no-progress watch
uses this second digest. When the pinned bytes cannot be recovered cheaply,
use their original digest, never substitute the current version of a file.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path

_LIMIT = 1024 * 1024
_NOISE = {
    "timestamp",
    "created_at",
    "exported_at",
    "updated_at",
    "generated_at",
    "export_time",
    "run_id",
    "dispatch_id",
    "job_id",
    "artifact_id",
    "version_id",
    "nonce",
    "log",
    "logs",
    "stdout",
    "stderr",
    "description",
    "comment",
    "comments",
    "note",
    "notes",
    "seed",
    "random_seed",
    "sample_id",
    "sample_ids",
    "trial_id",
    "dataset_id",
    "data_version",
}
_HEADER = re.compile(r"^\s*#?\s*(?:exported|generated|timestamp|[\w./-]+\.log)(?:[ :=]|$)", re.I)


def _meaningful(fields):
    return {k: v for k, v in fields.items() if k.strip().casefold() not in _NOISE}


def _payload(text):
    """Ignore export annotations, keeping actual measurements (including zero)."""
    text = text.strip()
    if not text:
        return None
    if text.startswith(("{", "[")):
        try:
            try:
                data = json.loads(text, object_hook=_meaningful)
            except json.JSONDecodeError:
                # Newline-delimited results often interleave log records.
                rows = [
                    json.loads(line, object_hook=_meaningful)
                    for line in text.splitlines()
                    if line.strip()
                ]
                data = [row for row in rows if row not in ({}, [])]
            return data or None
        except (ValueError, RecursionError):
            pass
    lines = [line for line in text.splitlines() if line.strip() and not _HEADER.match(line)]
    if not lines:
        return None
    for delimiter in (",", "\t"):
        if delimiter in lines[0] and len(lines) > 1:
            try:
                rows = csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter, strict=True)
                header = next(rows)
                if len(header) != len(set(header)) or not any(
                    k.casefold() in _NOISE for k in header
                ):
                    break
                data = [_meaningful(dict(zip(header, row, strict=True))) for row in rows]
                return data if any(data) else None
            except (csv.Error, ValueError):
                break
    return "\n".join(lines)


def content_signal(content, name=""):
    if str(name).casefold().endswith((".log", ".stdout", ".stderr")):
        return None
    if not isinstance(content, str) or len(content) > _LIMIT:
        return content
    try:
        data = _payload(content)
        if data is None:
            return None
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
    except RecursionError:
        raw = content
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def material_signal(state, row):
    """Read only bounded workspace files or the indicated registered artifact."""
    expected = row.get("sha256") or row.get("content_hash")
    expected = expected.removeprefix("sha256:") if isinstance(expected, str) else None
    name = row.get("project_path") or row.get("path")
    try:
        if artifact := row.get("artifact_id"):
            # The progress watch is on every return. Do not read a whole tensor
            # or traverse Git history merely to decide whether to offer a cue.
            from core.ledger import workspace_store

            if not isinstance(artifact, str) or not getattr(state, "project_worktree", None):
                return expected
            head = workspace_store(state.project_worktree).head(artifact, include_saves=False)
            if (not head or row.get("version") not in (None, head.version)
                    or (expected and expected != head.sha256)):
                return expected
            name = head.path
            expected = head.sha256
        if isinstance(name, str) and getattr(state, "project_worktree", None):
            from core.project_workspace import ordinary_workspace_file

            root = Path(state.project_worktree).resolve()
            path = root / name
            if not ordinary_workspace_file(root, path, source=True) or not path.is_file():
                return expected
            if path.stat().st_size > _LIMIT:
                return expected
            with path.open("rb") as stream:
                blob = stream.read(_LIMIT + 1)
            if len(blob) > _LIMIT or (expected and hashlib.sha256(blob).hexdigest() != expected):
                return expected
            content = blob.decode("utf-8")
        else:
            return expected
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError):
        return expected
    return content_signal(content, name or "")


def receipt_signals(state, receipt):
    for pin in receipt.get("returned_artifacts") or ():
        if isinstance(pin, dict) and pin.get("content_hash"):
            if signal := material_signal(state, pin):
                yield signal
    # Only an actual archived measurement can distinguish two trials whose
    # summaries coincide. A seed, new dispatch or sample ID claim cannot.
    child = receipt.get("child_run_id")
    if not (
        isinstance(child, str)
        and child
        and Path(child).name == child
        and child not in {".", ".."}
        and getattr(state, "root", None)
    ):
        return
    for observation in receipt.get("observations") or ():
        if not isinstance(observation, dict) or observation.get("conformance") not in {
            "passed",
            "failed",
        }:
            continue
        from nodes.experiment.tools.study_measurement import archive_current

        if archive_current(state.root.parent / child, observation):
            yield "labels:" + observation["labels_sha256"]
            yield "predictions:" + observation["predictions_sha256"]
