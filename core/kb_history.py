"""Immutable revisions behind the existing JSONL head, never a second authority.

A snapshot is committed only when reachable from the current head. An interrupted
head replacement may leave an orphan blob, which readers deliberately ignore.
"""
from __future__ import annotations

from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile


def atomic_write(path: Path, data: bytes, *, publish_guard=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Prepare and sync bytes before taking any source-version lock.
        with publish_guard() if publish_guard else nullcontext():
            os.replace(name, path)
        if hasattr(os, "O_DIRECTORY"):
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def digest(record: dict) -> str:
    return hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def payload(record: dict) -> dict:
    return {k: v for k, v in record.items() if k not in {"revision", "_history_hash", "_previous_hash"}}


def directory(head_path: Path) -> Path:
    return head_path.parent / ".kb_history" / head_path.stem


def snapshot(head_path: Path, record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "_history_hash"}
    key = digest(body)
    target = directory(head_path) / (key + ".json")
    if not target.exists():
        atomic_write(target, json.dumps(body, ensure_ascii=False, sort_keys=True).encode())
    return key


def prepare(head_path: Path, old: dict | None, new: dict) -> None:
    if old and payload(old) == payload(new):
        new.update({k: old[k] for k in ("revision", "_history_hash", "_previous_hash") if k in old})
        return
    previous = None
    if old:
        previous = old.get("_history_hash") or snapshot(head_path, {**old, "revision": old.get("revision", 0)})
    new["revision"] = int((old or {}).get("revision", 0)) + 1
    new["_previous_hash"] = previous
    new["_history_hash"] = snapshot(head_path, new)


def read(head_path: Path, head: dict, revision: int) -> dict | None:
    current = dict(head)
    seen = set()
    while current:
        if int(current.get("revision", 0)) == revision:
            return current
        key = current.get("_previous_hash")
        if not key or key in seen or len(str(key)) != 64 or any(c not in "0123456789abcdef" for c in key):
            return None
        seen.add(key)
        target = directory(head_path) / (key + ".json")
        value = json.loads(target.read_text(encoding="utf-8"))
        if digest(value) != key or value.get("id") != head.get("id"):
            raise ValueError("KB revision integrity mismatch")
        current = {**value, "_history_hash": key}
    return None
