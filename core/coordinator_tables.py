"""Small result tables computed by the coordinator in this assignment.

Only read named, published outputs at their recorded versions. Shell commands,
stdout, scripts and files found by scanning the project are never model input.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re

from core.project_workspace import ordinary_workspace_file
from core.secrets import contains_secret
from core.workspace_files import _past_inputs
from shared.lib.filesystem import open_regular_input

_MAX_BYTES = 12 * 1024
_MAX_TABLES = 6
_LABEL = re.compile(r"[\w%Δδµ±()°.,: /+−-]{1,56}")
_SENSITIVE = re.compile(
    r"(?:^|[\W_])(?:api[_-]?key|token|password|passwd|credential|cookie|secret|auth|private|"
    r"email|phone|address|patient|姓名|电话|邮箱|密钥)(?:$|[\W_])", re.I,
)


def _number(value):
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _table(data, suffix):
    """Keep whole numeric comparisons. Don't excerpt long per-subject series."""
    if contains_secret(data):
        return
    if suffix == ".json":
        obj = json.loads(data)
        if isinstance(obj, dict):
            obj = [obj]
        if not isinstance(obj, list) or not obj or not isinstance(obj[0], dict):
            return
        names = list(obj[0])
        if not all(isinstance(r, dict) and list(r) == names for r in obj):
            return
        rows = [names] + [[str(v) for v in r.values()] for r in obj]
    else:
        rows = list(csv.reader(io.StringIO(data), delimiter="\t" if suffix == ".tsv" else ",", strict=True))
    if not 2 <= len(rows) <= 25 or not 2 <= len(rows[0]) <= 40:
        return
    if len(set(rows[0])) != len(rows[0]) or any(not k or _SENSITIVE.search(k) for k in rows[0]):
        return
    for row in rows:
        if len(row) != len(rows[0]) or any(cell and not _LABEL.fullmatch(cell) for cell in row):
            return
    if any(sum(map(_number, row)) < 2 for row in rows[1:]):
        return
    return rows


def _read(root, name, digest):
    path = root / name
    if not ordinary_workspace_file(root, path, source=True):
        return
    with os.fdopen(open_regular_input(path), "rb") as stream:
        if os.fstat(stream.fileno()).st_nlink != 1:
            return
        data = stream.read(_MAX_BYTES + 1)
    if len(data) <= _MAX_BYTES and hashlib.sha256(data).hexdigest() == digest:
        return data.decode("utf-8-sig")


def current(state, pins):
    """Unrelated edits, including creation of a manuscript, do not invalidate the data."""
    try:
        root = Path(state.project_worktree).resolve()
        return bool(pins) and all(_read(root, path, digest) for path, digest in pins.items())
    except (AttributeError, TypeError, ValueError, OSError, RuntimeError):
        return False


def _materials(jobs):
    for job in jobs:
        if not isinstance(job, dict) or job.get("node_type") != "writing":
            continue
        inputs = job.get("node_inputs") or {}
        if not isinstance(inputs, dict):
            continue
        plan = inputs.get("writing_work") or {}
        if (not isinstance(plan, dict) or plan.get("scope") not in (None, "complete_manuscript")
                or inputs.get("edit_target") or plan.get("edit_target")):
            continue
        if plan.get("scope") == "complete_manuscript" or inputs.get("complete_manuscript") is True:
            paths = plan.get("material_paths", inputs.get("material_paths"))
            if paths is None:
                yield None
            elif isinstance(paths, list):
                yield [str(Path(s)) for s in paths if isinstance(s, str)]


def _receipts(messages):
    """Walk only this caller's messages. A compressed or failed receipt grants nothing."""
    for message in reversed(messages):
        if (message.origin == "caller" and message.role == "user"
                or message.role == "tool" and message.name in {"run_node", "run_nodes_parallel"}):
            break
        if message.role != "tool" or message.name != "run_bash" or message.origin != "tool":
            continue
        try:
            record = json.loads(message.content)
        except (ValueError, TypeError):
            continue
        if (isinstance(record, dict) and record.get("status") == "success"
                and record.get("publication_status") == "published" and record.get("returncode") == 0
                and isinstance(record.get("published"), list) and record.get("workspace_revision")):
            yield record


def _label_count(table):
    """A named example is easier to interpret than a series of identifiers or totals."""
    varying_labels = [
        len(set(column)) for column in zip(*table[1:])
        if all(len(v) > 2 and "_" not in v and any(c.isalpha() for c in v)
               and not _number(v) for v in column)
    ]
    return max(varying_labels, default=0)


def published_tables(state, messages, jobs):
    """Collect verified comparisons for one whole-manuscript handoff."""
    scopes = list(_materials(jobs))
    if not scopes or not getattr(state, "project_worktree", None):
        return [], {}
    root = Path(state.project_worktree).resolve()
    candidates = {}
    for row in _receipts(messages):
        for name in row["published"]:
            if not isinstance(name, str) or Path(name).suffix.lower() not in {".csv", ".tsv", ".json"}:
                continue
            if any(scope is None or any(name == p or name.startswith(p + "/") for p in scope)
                   for scope in scopes):
                candidates.setdefault(name, row["workspace_revision"])
    tables, pins, remaining = [], {}, 6000
    for name, revision in list(candidates.items())[:24]:
        try:
            source = {"from_revision": {"id": revision, "files": "outputs"}}
            digest = _past_inputs(root, source, [name], "create")[name]["sha256"]
            data = _read(root, name, digest)
            table = _table(data, Path(name).suffix.lower()) if data and len(data) <= remaining else None
        except (ValueError, OSError, TypeError, KeyError, RuntimeError, csv.Error):
            continue
        if table and digest not in pins.values():
            tables.append(table)
            pins[name] = digest
            remaining -= len(data)
            if len(tables) == _MAX_TABLES:
                break
    if tables:
        # Keep a full comparison, including denominators and both arms. Never
        # slice out a favorable row or splice numbers from separate tables.
        index = max(range(len(tables)), key=lambda i: _label_count(tables[i]))
        if _label_count(tables[index]) >= 3:
            path = list(pins)[index]
            return [tables[index]], {path: pins[path]}
    return tables, pins
