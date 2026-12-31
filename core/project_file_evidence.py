"""Digest ordinary worktree files under the current reader's project scope."""

from __future__ import annotations

import hashlib
import os
import stat
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property, lru_cache
from pathlib import Path

from core.project_workspace import ordinary_workspace_file
from shared.lib.filesystem import open_regular_input

MAX_BYTES = 16 * 1024 * 1024


def _version(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not 0 < info.st_size <= MAX_BYTES or not info.st_mode & 0o444):
        raise ValueError("Not an ordinary source file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _digest(path: Path, version: tuple) -> str:
    # Do not cache errors. A later read might have permission or a stable view.
    with os.fdopen(open_regular_input(path), "rb") as stream:
        if _version(os.fstat(stream.fileno())) != version:
            raise ValueError("Source replaced")
        digest = hashlib.sha256()
        remaining = version[2]
        while remaining:
            chunk = stream.read(min(remaining, 256 * 1024))
            if not chunk:
                raise ValueError("Source truncated")
            remaining -= len(chunk)
            digest.update(chunk)
        if _version(os.fstat(stream.fileno())) != version or _version(path.lstat()) != version:
            raise ValueError("Source changed")
    return digest.hexdigest()


_cached_digest = lru_cache(maxsize=512)(_digest)
_request_digests = ContextVar("project_file_request_digests", default=None)


@contextmanager
def fresh_source_digests():
    """Share file reads within one outgoing request, never across sends.

    On a coarse filesystem clock, two versions of a file can have identical
    inode, size, mtime and ctime. The next request must read the bytes again.
    """
    token = _request_digests.set(lru_cache(maxsize=512)(_digest))
    try:
        yield
    finally:
        _request_digests.reset(token)


class ProjectFiles:
    """A batch of reads for one operation, never saved in the run state."""

    def __init__(self, state):
        self.state = state

    @cached_property
    def root(self):
        return Path(self.state.project_worktree).resolve(strict=True)

    @cached_property
    def hidden(self):
        from core.review_dialogue import withheld_files

        return withheld_files(self.state)

    def observe(self, path: Path, *, cached=False) -> dict | None:
        """Only the byte digest can be cached. Recheck file permissions on every call."""
        try:
            if (path in self.hidden or not ordinary_workspace_file(self.root, path, source=True)
                    or path.resolve(strict=True) != path or not os.access(path, os.R_OK)):
                return None
            version = _version(path.lstat())
            read = (_request_digests.get() or _cached_digest) if cached else _digest
            digest = read(path, version)
            return {"project_path": path.relative_to(self.root).as_posix(),
                    "bytes": version[2], "sha256": digest}
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            return None
