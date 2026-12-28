"""Small, explicit, read-only projections. Never mount another checkout in a worker."""

import hashlib
import os
import re
from pathlib import Path

from app.services.harness_imports import harness_module

_DIRECTORIES = ("notes", "plan", "experiments", "experiments/results", "paper", "reviews")
_SUFFIXES = {".md", ".txt", ".py", ".csv", ".tex", ".json", ".tsv"}
_MAX_BYTES = 64_000


def _eligible(root, path):
    return (
        path.suffix.lower() in _SUFFIXES
        and not path.name.startswith(".")
        and len(path.name) <= 128
        and not re.search(
            r"[\x00-\x1f\\]|secret|credential|password|private.key|token\.", path.name, re.I
        )
        and path.resolve() == path
        and path.is_file()
        and path.stat().st_nlink == 1
        and 0 < path.stat().st_size <= _MAX_BYTES
        and harness_module("core.project_workspace").ordinary_workspace_file(
            root, path, source=True
        )
    )


def filenames(root: Path, request_text=""):
    result = []
    for relative in _DIRECTORIES:
        folder = root / relative
        if not folder.is_dir() or folder.resolve() != folder:
            continue
        found = []
        for i, path in enumerate(folder.iterdir()):
            if i >= 256:
                break
            try:
                if _eligible(root, path):
                    found.append(path.relative_to(root).as_posix())
            except (OSError, RuntimeError):
                continue
        ordered = sorted(found, key=lambda p: (len(p), p))
        result.extend(
            name for i, name in enumerate(ordered) if i < 8 or Path(name).name in request_text
        )
    return result


def attachment_excerpts(catalogue, uploads, names):
    """Read only this submission's verified staged text, without binding a study."""
    rows = []
    for name in names:
        ref = uploads[name]
        if Path(name).suffix.lower() not in _SUFFIXES or not 0 < ref["size_bytes"] <= _MAX_BYTES:
            raise ValueError("Unsupported preview")
        path = harness_module("core.materials").staged_original(catalogue.root, ref["sha256"])
        body = path.read_bytes()
        if (
            len(body) != ref["size_bytes"]
            or b"\0" in body
            or catalogue.repository._secret_like(body)
            or harness_module("core.secrets").contains_secret(body.decode("utf-8"))
        ):
            raise ValueError("Unreadable or sensitive attachment")
        rows.append(
            dict(name=name, sha256=ref["sha256"], content=body.decode("utf-8"), origin="upload")
        )
    return rows


def excerpts(catalogue, refs):
    data = catalogue._checked(catalogue.read())
    rows = []
    for ref in refs:
        ws = data["workspaces"].get(ref.workspace_id)
        if not ws or ws.get("unavailable"):
            raise ValueError("Unavailable source")
        root = Path(ws["path"])
        if ref.name not in filenames(root, ref.name):
            raise ValueError("Unknown source file")
        path = root / ref.name
        stat = path.stat()
        with path.open("rb") as stream:
            if not os.path.samestat(stat, os.fstat(stream.fileno())):
                raise ValueError("Replaced source")
            body = stream.read(_MAX_BYTES + 1)
        if (
            len(body) != stat.st_size
            or len(body) > _MAX_BYTES
            or b"\0" in body
            or catalogue.repository._secret_like(body)
            or re.search(
                rb"(?i)sk-[\w-]{16,}|bearer\s+[\w.-]{16,}|(?:password|api[_-]?key|secret|token)\s*[:=]",
                body,
            )
            or harness_module("core.secrets").contains_secret(body.decode("utf-8"))
            or not _eligible(root, path)
            or path.stat().st_mtime_ns != stat.st_mtime_ns
            or not os.path.samestat(stat, path.stat())
        ):
            raise ValueError("Unreadable or sensitive reference")
        rows.append(
            dict(
                workspace_id=ref.workspace_id,
                name=ref.name,
                sha256=hashlib.sha256(body).hexdigest(),
                content=body.decode("utf-8"),
            )
        )
    return rows
