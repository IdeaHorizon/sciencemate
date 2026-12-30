"""Project-owned working state, explicit branches, and lossless legacy adoption.

Git owns revisions. This catalogue only binds stable workspace identities and
conversation runtimes to directories. Neither the current HEAD nor scientific
approval is duplicated here. Legacy worktrees are retained, including ignored
files and their original Git histories; immutable byte snapshots protect dirty
work and make migration conflicts inspectable without rewriting evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING
from uuid import uuid4

from app.services.project_repository import ResearchWorkspaceConflictError, WorkspaceCatalogueError
from app.services.say import SaidToAPerson, readable_size


class SnapshotBusyError(SaidToAPerson, ResearchWorkspaceConflictError):
    def __init__(self):
        super().__init__(
            "工作区正在写入，请等待当前工具完成后重试。",
            en="The workspace is being written. Retry after the current tool finishes.",
        )


class SnapshotBlockedError(SaidToAPerson, ValueError):
    """A snapshot restriction with an actionable, localised explanation."""


_LEDGER = ".research/ledger/records.jsonl"


if TYPE_CHECKING:
    from app.services.project_repository import GitProjectRepository

PRIMARY = "primary"
PUBLISHED_REF = "refs/research/published"
WORKSPACE_FILE = ".research/workspace.json"
LAYOUT_ALIASES = {
    "hypothesis": "plan",
    "experiment": "experiments",
    "writing": "paper",
    "postprocess": "figures",
}


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.touch(mode=0o600)
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8"
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _working_path(relative: str) -> bool:
    """Conversation/process state is retained at its source, never merged as science."""
    parts = Path(relative).parts
    if Path(relative).suffix in {".tmp", ".swp", ".pyc"}:
        return False
    if any(
        part in {".venv", "__pycache__", ".pytest_cache", "node_modules", "cache", "build"}
        for part in parts
    ) or Path(relative).name in {".DS_Store"}:
        return False
    return (
        bool(parts)
        and parts[0] != ".git"
        and not relative.startswith(
            (
                ".research/runtime/",
                ".research/cache/",
                ".research/locks/",
                ".research/orchestration/sessions/",
                ".research/worktrees/",
            )
        )
        and relative != WORKSPACE_FILE
    )


def read_workspace_catalogue(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise WorkspaceCatalogueError(path) from exc
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("workspaces"), dict)
    ):
        raise WorkspaceCatalogueError(path) from ValueError("Expected a v1 workspace catalogue")
    return data


def workspace_relocation(
    catalogue: dict, project: Path, worktrees: Path,
) -> Callable[[str], str]:
    """Map recorded addresses without changing the workspace or conversation they identify."""
    old_project = Path(catalogue.get("project_root") or catalogue["workspaces"][PRIMARY]["path"])
    old_worktrees = Path(catalogue.get("worktree_root") or worktrees)

    def relocated(value: str) -> str:
        path = Path(value)
        for previous, current in ((old_worktrees, worktrees), (old_project, project)):
            if path.is_relative_to(previous):
                return str(current / path.relative_to(previous))
        return str(path)

    return relocated


@lru_cache(maxsize=256)
def _snapshot_identity(archive: Path, stamp: tuple[int, ...]) -> tuple[str, str, str, str]:
    """Cache only the identity of an immutable manifest, invalidating on replacement or edit."""
    snapshot = json.loads(archive.read_text(encoding="utf-8"))
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("files"), dict):
        raise ValueError("Invalid archived workspace manifest")
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return digest, snapshot["session_id"], snapshot["branch"], Path(snapshot["path"]).name


def _legacy_id(session_id: str) -> str:
    return f"legacy-{session_id}"


class WorkspaceCatalogue:
    def __init__(self, repository: GitProjectRepository, project_id: str):
        self.repository = repository
        self.project_id = repository._safe_id(project_id, "project id")
        self.root = repository.project_path(project_id)
        self.git_dir = (self.root / ".git").resolve()
        if not self.git_dir.is_dir():
            raise ValueError("Project repository root is unavailable")
        self.directory = self.git_dir / "research"
        self.path = self.directory / "workspaces.json"
        if (self.git_dir != self.root / ".git" or self.path.resolve() != self.path
                or (self.root / ".research").resolve() != self.root / ".research"):
            raise WorkspaceCatalogueError(self.path)

    def _checked(self, data: dict) -> dict:
        """Conversations may share research files, never each other's runtime."""
        from app.services.project_repository import _worktree_dir_name

        if not data:
            return data
        worktrees = self.repository.owned_worktrees(self.project_id, catalogue=data)
        if data.get("project_id") != self.project_id:
            raise WorkspaceCatalogueError(self.path)
        for key, workspace in data["workspaces"].items():
            path = Path(workspace["path"])
            if key == PRIMARY:
                owned = path == self.root
            elif key.startswith("legacy-"):
                owned = path != worktrees and path.is_relative_to(worktrees)
            else:
                name = self.repository._safe_id(key, "workspace id")
                owned = path == worktrees / "workspaces" / name
            if not owned or workspace.get("id") != key or path.resolve() != path:
                raise WorkspaceCatalogueError(self.path)
        seen = set()
        for sid, binding in data.get("sessions", {}).items():
            self.repository._safe_id(sid, "session id")
            path = Path(binding["runtime_path"])
            allowed = {worktrees / "runtime" / _worktree_dir_name(sid) / "runs"}
            origin = data["workspaces"].get(_legacy_id(sid))
            if origin and origin.get("branch") == f"session/{sid}":
                allowed.update(self._legacy_runtime_paths(Path(origin["path"])))
            if path not in allowed or path.resolve() != path or path in seen:
                raise WorkspaceCatalogueError(self.path)
            seen.add(path)
        return data

    def read(self) -> dict:
        data = read_workspace_catalogue(self.path)
        if data is None:
            return {}
        try:
            return self._rebase_locations(data)
        except (KeyError, OSError, TypeError, ValueError) as exc:
            raise WorkspaceCatalogueError(self.path) from exc

    def _rebase_locations(self, data: dict) -> dict:
        # Addresses belong to this installation. A supported app-data move
        # rebases control paths; immutable research snapshots keep their original
        # source addresses as historical evidence.
        current_worktrees = self.repository._project_worktrees(self.project_id, catalogue=data)

        relocated = workspace_relocation(data, self.root, current_worktrees)

        sessions = data.get("sessions", {})
        if not isinstance(sessions, dict):
            raise ValueError("Expected a map of session bindings")
        for workspace in data["workspaces"].values():
            workspace["path"] = relocated(workspace["path"])
        for binding in sessions.values():
            if not isinstance(binding, dict) or not isinstance(binding.get("workspace_id"), str):
                raise ValueError("Invalid session workspace binding")
            binding["runtime_path"] = relocated(binding["runtime_path"])
        data["preserved_runtime_paths"] = [
            relocated(value) for value in data.get("preserved_runtime_paths", [])
        ]
        data["project_root"] = str(self.root)
        data["worktree_root"] = str(current_worktrees)
        return data

    def refresh_locations(self) -> None:
        if not self.path.is_file():
            return
        with self.repository._project_lock(self.project_id):
            data = self._checked(self.read())
            _atomic_json(self.path, data)
            for workspace in data["workspaces"].values():
                if Path(workspace["path"]).is_dir():
                    self.descriptor(workspace)

    def descriptor(self, workspace: dict) -> None:
        target = Path(workspace["path"]) / WORKSPACE_FILE
        if target.resolve() != target:
            raise WorkspaceCatalogueError(self.path)
        exclude = self.git_dir / "info" / "exclude"
        if exclude.resolve() != exclude:
            raise WorkspaceCatalogueError(self.path)
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text() if exclude.exists() else ""
        rules = [
            "/" + WORKSPACE_FILE,
            "/.research/runtime/",
            "/.research/worktrees/",
            "/.research/locks/",
            "/.research/cache/",
        ]
        missing = [rule for rule in rules if rule not in existing.splitlines()]
        if missing:
            exclude.write_text(existing.rstrip() + "\n" + "\n".join(missing) + "\n")
        _atomic_json(
            Path(workspace["path"]) / WORKSPACE_FILE,
            {
                "version": 1,
                "project_id": self.project_id,
                "workspace_id": workspace["id"],
                "branch": workspace["branch"],
                "layout_aliases": LAYOUT_ALIASES,
                "layout_version": 2,
                "evidence_archive": str(self.directory / "archive/blobs"),
                "project_runtime_path": str(self.root / ".research/runtime/project"),
                "runtime_catalogue": str(self.path),
            },
        )

    def ensure(self) -> dict:
        data = self._checked(self.read())
        if data:
            return data
        with self.repository._project_lock(self.project_id):
            data = self._checked(self.read())
            if data:
                return data
            head = self.repository._git(self.root, "rev-parse", "HEAD")
            if not self.repository._git(
                self.root, "rev-parse", "--verify", PUBLISHED_REF, check=False
            ):
                self.repository._git(self.root, "update-ref", PUBLISHED_REF, head)
            primary = {
                "id": PRIMARY,
                "title": "Current research",
                "path": str(self.root),
                "branch": "main",
                "base_commit": head,
            }
            data = {
                "version": 1,
                "project_id": self.project_id,
                "project_root": str(self.root),
                "worktree_root": str(self.repository._project_worktrees(self.project_id)),
                "active": PRIMARY,
                "workspaces": {PRIMARY: primary},
                "sessions": {},
                "profile": {},
                "migration": {"sources": [], "conflicts": []},
            }
            self._checked(data)
            with ExitStack() as stack:
                # Old workers know only their conversation lock. Never import
                # a directory while its process can still change the evidence.
                from app.services.project_repository import _the_file_lock

                filelock = _the_file_lock()
                for _, source, _ in self._legacy_worktrees():
                    for lock in self._legacy_runtime(source).glob("*/.chat.lock"):
                        handle = stack.enter_context(lock.open("a+"))
                        try:
                            filelock.acquire(handle, blocking=False)
                        except OSError as exc:
                            raise ResearchWorkspaceConflictError(
                                "Legacy research worker is still attached. "
                                "Finish or stop the old "
                                "agent before workspace migration; remote jobs are retained."
                            ) from exc
                        stack.callback(filelock.release, handle)
                self._adopt_legacy(data)
                self._adopt_knowledge(data)
                self._adopt_jobs()
                self._normalize_layout(data)
            self.descriptor(primary)
            _atomic_json(self.path, data)
            return data

    def _legacy_checkout(self, path: Path) -> Path:
        # A Git worktree registered outside platform storage remains external.
        # Check before locking legacy conversations or writing any descriptors.
        # Old child lanes were nested in their parent conversation checkout.
        worktrees = self.repository.owned_worktrees(self.project_id)
        if path == worktrees or not path.is_relative_to(worktrees):
            raise WorkspaceCatalogueError(self.path)
        runtime = self._legacy_runtime(path)
        if path.resolve() != path or runtime.resolve() != runtime:
            raise WorkspaceCatalogueError(self.path)
        return path

    def _legacy_worktrees(self) -> list[tuple[str, Path, str]]:
        entries = self.repository._git(self.root, "worktree", "list", "--porcelain").split("\n\n")
        found = []
        for entry in entries:
            fields = dict(line.split(" ", 1) for line in entry.splitlines() if " " in line)
            branch = fields.get("branch", "")
            if branch.startswith("refs/heads/session/"):
                source_id = branch.removeprefix("refs/heads/session/")
            elif branch.startswith("refs/heads/lane/"):
                # Child lanes are research sources, never conversation identities.
                source_id = "lane-" + hashlib.sha256(branch.encode()).hexdigest()[:24]
            else:
                continue
            checkout = self._legacy_checkout(Path(fields["worktree"]))
            found.append((source_id, checkout, branch.removeprefix("refs/heads/")))
        return sorted(found)

    def _snapshot(self, source: Path, *, legacy: bool = False) -> dict:
        """Classify entries without following targets, including directory junctions.

        A legacy checkout is retained in place. An excluded cache can therefore
        carry a source-only record. Other snapshots must be reproducible from
        archived bytes and cannot silently omit inaccessible research files.
        """
        files = {}
        pending = [source]
        path = source
        try:
            while pending:
                path = pending.pop()
                with os.scandir(path) as entries:
                    children = sorted(Path(entry.path) for entry in entries)
                for path in children:
                    relative = path.relative_to(source).as_posix()
                    if path.name == ".git" or relative == ".research/worktrees":
                        continue
                    info = path.lstat()
                    if stat.S_ISLNK(info.st_mode):
                        files[relative] = {"symlink": os.readlink(path)}
                    elif getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        if not legacy or _working_path(relative):
                            raise SnapshotBlockedError(
                                f"无法安全归档重解析点 {relative}，请改用普通文件后重试。",
                                en=f"Cannot archive reparse point {relative}. Verify its target "
                                "and restore a regular file in the original workspace, then retry.",
                            )
                        files[relative] = {
                            "source_only": "excluded reparse point",
                            "reparse_tag": getattr(info, "st_reparse_tag", None),
                        }
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                    elif stat.S_ISREG(info.st_mode):
                        files[relative] = self._archive_file(path)
        except OSError as exc:
            relative = path.relative_to(source).as_posix()
            raise SnapshotBlockedError(
                f"无法归档 {relative}。请检查原工作区的文件、读取权限和磁盘空间后重试。",
                en=f"Cannot archive {relative}. Check the original file, access permissions "
                "and free disk space, then retry.",
            ) from exc
        return files

    def _archive_file(self, path: Path) -> dict:
        digest = _hash_file(path)
        blob = self.directory / "archive" / "blobs" / digest[:2] / digest[2:]
        if not blob.exists():
            blob.parent.mkdir(parents=True, exist_ok=True)
            temporary = blob.with_name(f".{digest}.{uuid4().hex}.tmp")
            try:
                shutil.copyfile(path, temporary)
                temporary.chmod(0o600)
                if _hash_file(temporary) != digest or _hash_file(path) != digest:
                    raise ValueError(
                        f"Legacy workspace changed while snapshotting: {path}"
                    )
                temporary.replace(blob)
            finally:
                temporary.unlink(missing_ok=True)
        return {"sha256": digest, "mode": path.stat().st_mode & 0o777}

    def _adopt_legacy(self, data: dict) -> None:
        candidates: dict[str, list[dict]] = {}
        repo = self.repository
        if repo._git(self.root, "diff", "--cached", "--name-only"):
            raise ValueError(
                "Preserve or commit the project's staged changes before legacy workspace adoption"
            )
        native_sources = []
        native_paths = set()
        for session_id, source, branch in self._legacy_worktrees():
            if not source.is_dir():
                head = repo._git(self.root, "rev-parse", branch)
                key = _legacy_id(session_id)
                repo._git(self.root, "update-ref", f"refs/research/archive/{session_id}/head", head)
                data["workspaces"][key] = {
                    "id": key,
                    "title": f"Unavailable preserved workspace: {session_id}",
                    "path": str(source),
                    "branch": branch,
                    "base_commit": head,
                    "unavailable": True,
                }
                data["migration"]["sources"].append(
                    {"workspace_id": key, "head": head, "unavailable": True}
                )
                self._register_legacy_runtime(data, session_id, source, branch, key)
                data["migration"]["conflicts"].append(
                    {
                        "path": f"workspace:{session_id}",
                        "current_hash": None,
                        "candidates": [],
                        "reason": (
                            "Original workspace is missing; Git history is retained. Restore its "
                            "location before adopting its research."
                        ),
                    }
                )
                continue
            from app.services.project_repository import ledger_module

            native = ledger_module().workspace_store(source)
            native_sources.append((session_id, source, native))
            native_paths.update(h.path for h in native.heads(include_retired=True).values())
            files = self._snapshot(source, legacy=True)
            head = repo._git(source, "rev-parse", "HEAD")
            base = repo._git(self.root, "merge-base", "main", branch)
            index_tree = repo._git(source, "write-tree")
            index_commit = repo._git(
                source,
                "commit-tree",
                index_tree,
                "-p",
                head,
                "-m",
                (
                    f"research: preserve legacy index\n\nSession-ID: "
                    f"{session_id}\nWorkspace-ID: {_legacy_id(session_id)}"
                ),
            )
            repo._git(self.root, "update-ref", f"refs/research/archive/{session_id}/head", head)
            repo._git(
                self.root, "update-ref", f"refs/research/archive/{session_id}/index", index_commit
            )
            snapshot = {
                "session_id": session_id,
                "path": str(source),
                "branch": branch,
                "head": head,
                "base": base,
                "index_commit": index_commit,
                "files": files,
            }
            snapshot_id = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
            _atomic_json(self.directory / "archive" / "snapshots" / f"{snapshot_id}.json", snapshot)
            source_key = _legacy_id(session_id)
            data["workspaces"][source_key] = {
                "id": source_key,
                "title": f"Preserved research: {session_id}",
                "path": str(source),
                "branch": branch,
                "base_commit": base,
                "legacy_snapshot": snapshot_id,
            }
            data["migration"]["sources"].append(
                {"workspace_id": source_key, "snapshot": snapshot_id}
            )
            self._register_legacy_runtime(data, session_id, source, branch, PRIMARY)
            # Tracked deletions matter as much as newly written files.
            tracked = set(
                filter(
                    None,
                    repo._git(self.root, "ls-tree", "-r", "--name-only", "-z", base).split("\0"),
                )
            )
            visible = set(
                filter(
                    None,
                    repo._git(
                        source, "ls-files", "--cached", "--others", "--exclude-standard", "-z"
                    ).split("\0"),
                )
            )
            for relative in sorted(tracked | files.keys()):
                if (
                    relative == ".research/ledger/records.jsonl"
                    or relative in native_paths
                    or not _working_path(relative)
                ):
                    continue
                record = files.get(relative)
                old = repo._git_blob_bytes(self.root, f"{base}:{relative}")
                old_hash = hashlib.sha256(old).hexdigest() if old is not None else None
                new_hash = (record or {}).get("sha256")
                if new_hash == old_hash and not (record or {}).get("symlink"):
                    continue
                candidates.setdefault(relative, []).append(
                    {
                        "workspace_id": source_key,
                        "record": record,
                        "base_hash": old_hash,
                        "ignored": relative not in visible and relative not in tracked,
                    }
                )
        adopted = []
        for relative, proposals in sorted(candidates.items()):
            target = self.root / relative
            current = _hash_file(target) if target.is_file() and not target.is_symlink() else None
            variants = {json.dumps(p["record"], sort_keys=True) for p in proposals}
            choice = proposals[0]
            record = choice["record"]
            wanted = (record or {}).get("sha256")
            # No last-writer or session-order winner for divergent science.
            safe = len(variants) == 1 and (
                current == wanted or all(current == p["base_hash"] for p in proposals)
            )
            blocked = self._archive_only(relative, record)
            if not blocked and all(proposal.get("ignored") for proposal in proposals):
                blocked = (
                    "ignored research file retained in source and immutable archive; "
                    "continue in the preserved workspace or register external storage"
                )
            if (
                not safe
                or blocked
                or (record or {}).get("symlink")
                or target.is_symlink()
                or target.is_dir()
            ):
                data["migration"]["conflicts"].append(
                    {
                        "path": relative,
                        "current_hash": current,
                        "candidates": proposals,
                        "reason": blocked or "divergent versions",
                    }
                )
                continue
            if current == wanted:
                committed = repo._git_blob_bytes(self.root, f"HEAD:{relative}")
                committed_hash = (
                    hashlib.sha256(committed).hexdigest() if committed is not None else None
                )
                if committed_hash != wanted:
                    adopted.append(relative)
                continue
            self._materialize(relative, record)
            adopted.append(relative)
        adopted.extend(self._adopt_native(data, native_sources))
        if adopted:
            for chunk in (adopted[i : i + 100] for i in range(0, len(adopted), 100)):
                repo._git(self.root, "add", "--all", "--", *chunk)
            repo._git(
                self.root,
                "commit",
                "-m",
                "research: adopt preserved session work",
                "-m",
                "Workspace-ID: primary\nMigration: session-workspaces-v1",
            )

    def _register_legacy_runtime(self, data, source_id, source, branch, workspace_id):
        runtime = str(self._legacy_runtime(source))
        if branch.startswith("session/"):
            data["sessions"][source_id] = {"workspace_id": workspace_id, "runtime_path": runtime}
        else:
            paths = data.setdefault("preserved_runtime_paths", [])
            if runtime not in paths:
                paths.append(runtime)

    @staticmethod
    def _legacy_runtime_paths(source: Path) -> tuple[Path, Path]:
        from app.services.session_runtime_paths import session_runs_root

        return session_runs_root(source), source / ".research/cache/runs"

    @classmethod
    def _legacy_runtime(cls, source: Path) -> Path:
        current, previous = cls._legacy_runtime_paths(source)
        return current if current.is_dir() or not previous.is_dir() else previous

    @staticmethod
    def _legacy_knowledge_files(head: Path) -> dict[Path, str]:
        """Only committed, reachable snapshots belong to the imported research."""
        from app.services.harness_imports import harness_module

        history = harness_module("core.kb_history")
        if head.is_symlink() or not head.is_file():
            raise ValueError("Unexpected legacy knowledge path")
        raw = head.read_bytes()
        files = {head: hashlib.sha256(raw).hexdigest()}
        directory = history.directory(head)
        for line in raw.splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("Invalid legacy knowledge head")
            key = record.pop("_history_hash", None)
            if key is None and not record.get("_previous_hash"):
                continue  # Unversioned legacy rows have no external dependencies.
            if key != history.digest(record):
                raise ValueError("Legacy knowledge head mismatch")
            if directory.is_symlink() or directory.parent.is_symlink():
                raise ValueError("Unexpected history directory")
            seen = set()
            while key is not None:
                if (
                    not isinstance(key, str)
                    or len(key) != 64
                    or any(char not in "0123456789abcdef" for char in key)
                    or key in seen
                ):
                    raise ValueError("Invalid legacy revision reference")
                seen.add(key)
                path = directory / (key + ".json")
                if path.is_symlink() or not path.is_file():
                    raise ValueError("Missing legacy revision")
                snapshot = path.read_bytes()
                value = json.loads(snapshot)
                if (
                    not isinstance(value, dict)
                    or value.get("id") != record.get("id")
                    or history.digest(value) != key
                ):
                    raise ValueError("Legacy revision integrity mismatch")
                files[path] = hashlib.sha256(snapshot).hexdigest()
                key = value.get("_previous_hash")
        return files

    def _adopt_knowledge(self, data: dict) -> None:
        """Adopt per-user legacy projections into the same versioned evidence view."""
        candidates: dict[str, list[dict]] = {}
        paths = []
        blocked: set[str] = set()
        heads: dict[str, str] = {}
        for home in self._legacy_project_homes():
            for head in sorted(home.glob("kb_*.jsonl")):
                try:
                    files = self._legacy_knowledge_files(head)
                except (OSError, ValueError):
                    blocked.add(head.name)
                    data["migration"]["conflicts"].append(
                        {
                            "path": ".research/knowledge/" + head.name,
                            "source_path": str(head),
                            "candidates": [],
                            "reason": "incomplete legacy knowledge history",
                        }
                    )
                    continue
                paths.extend((home, head.name, path, digest) for path, digest in files.items())
        for home, name, path, digest in paths:
            blob = self.directory / "archive/blobs" / digest[:2] / digest[2:]
            blob.parent.mkdir(parents=True, exist_ok=True)
            if not blob.exists():
                shutil.copyfile(path, blob)
            if _hash_file(blob) != digest:
                raise ValueError(f"Legacy knowledge changed during adoption: {path}")
            relative = ".research/knowledge/" + path.relative_to(home).as_posix()
            heads[relative] = name
            candidates.setdefault(relative, []).append(
                {
                    "workspace_id": "knowledge-"
                    + hashlib.sha256(str(home).encode()).hexdigest()[:12],
                    "record": {"sha256": digest, "mode": 0o600},
                    "source_path": str(path),
                }
            )
        missing = []
        for relative, proposals in candidates.items():
            target = self.root / relative
            hashes = {p["record"]["sha256"] for p in proposals}
            current = _hash_file(target) if target.is_file() else None
            if len(hashes) > 1 or (current and current not in hashes):
                blocked.add(heads[relative])
                data["migration"]["conflicts"].append(
                    {
                        "path": relative,
                        "current_hash": current,
                        "candidates": proposals,
                        "reason": "divergent legacy knowledge",
                    }
                )
            elif current is None:
                missing.append(relative)
        # A divergent head must not import either user's historical bytes into Git.
        # Publish heads last, once every referenced blob is in place.
        changed = [path for path in missing if heads[path] not in blocked]
        for relative in changed:
            if self._archive_only(relative, candidates[relative][0]["record"]):
                raise ValueError(
                    f"Legacy knowledge requires private review before adoption: {relative}"
                )
        for relative in sorted(changed, key=lambda path: path.endswith(".jsonl")):
            self._materialize(relative, candidates[relative][0]["record"])
        if changed:
            for start in range(0, len(changed), 100):
                self.repository._git(self.root, "add", "--", *changed[start : start + 100])
            self.repository._git(
                self.root,
                "commit",
                "-m",
                "research: preserve project knowledge",
                "-m",
                "Workspace-ID: primary\nMigration: knowledge-view-v1",
            )

    def _adopt_jobs(self) -> None:
        target = self.root / ".research/runtime/project/jobs.jsonl"
        if target.exists():
            return
        sources = [
            home / "jobs.jsonl"
            for home in self._legacy_project_homes()
            if (home / "jobs.jsonl").exists()
        ]
        records, seen, origins = [], set(), {}
        for source in sources:
            raw = source.read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            blob = self.directory / "archive/blobs" / digest[:2] / digest[2:]
            blob.parent.mkdir(parents=True, exist_ok=True)
            if not blob.exists():
                blob.write_bytes(raw)
            for line in raw.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                job_id = row.get("job_id")
                if job_id:
                    origins.setdefault(job_id, set()).add(str(source))
                if line not in seen:
                    records.append(row)
                    seen.add(line)
        # Multiple legacy journals cannot establish scheduler truth by order.
        for job_id, paths in origins.items():
            if len(paths) > 1:
                records.append(
                    {
                        "_op": "update",
                        "job_id": job_id,
                        "status": "unknown",
                        "note": (
                            "Preserved from multiple legacy journals; verify live scheduler state"
                            " before continuing"
                        ),
                    }
                )
        if records:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".jobs-{uuid4().hex}.tmp")
            temporary.write_text(
                "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
            )
            temporary.replace(target)

    def _legacy_project_homes(self) -> list[Path]:
        from app.config import data_root, the_projects_home

        state = data_root("state")
        return [
            the_projects_home() / self.project_id,
            *sorted((state / "users").glob(f"*/projects/{self.project_id}")),
        ]

    def _seed_legacy_knowledge(self, source: Path, target: Path, workspace_id: str) -> None:
        """A legacy branch's KB lived outside Git. Preserve its recorded project view."""
        allowed = {home.resolve() for home in self._legacy_project_homes() if home.is_dir()}
        recorded = set()
        for summary in self._legacy_runtime(source).glob("*/summary.json"):
            data = json.loads(summary.read_text())
            if data.get("project_id") == self.project_id and data.get("project_root"):
                recorded.add(Path(data["project_root"]).resolve())
        candidates = (recorded & allowed) if recorded else allowed
        if len(candidates) != 1:
            return  # Divergent journals remain in the explicit migration review.
        home = candidates.pop()
        touched = []
        files = {}
        for head in sorted(home.glob("kb_*.jsonl")):
            files.update(self._legacy_knowledge_files(head))
        for path, digest in files.items():
            relative = ".research/knowledge/" + path.relative_to(home).as_posix()
            destination = target / relative
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
            if _hash_file(destination) != digest:
                raise ValueError("Legacy knowledge changed while creating research branch")
            touched.append(relative)
        if touched:
            for start in range(0, len(touched), 100):
                self.repository._git(target, "add", "--", *touched[start : start + 100])
            self.repository._git(
                target,
                "commit",
                "-m",
                "research: retain legacy knowledge view",
                "-m",
                f"Workspace-ID: {workspace_id}",
            )

    def _archive_only(self, relative: str, record: dict | None) -> str | None:
        if not record or "sha256" not in record:
            return None
        from app.config import settings

        digest = record["sha256"]
        blob = self.directory / "archive/blobs" / digest[:2] / digest[2:]
        if blob.stat().st_size > settings.project_git_max_blob_bytes:
            return (
                "large file retained in immutable archive and original workspace; "
                "external storage registration required"
            )
        with blob.open("rb") as stream:
            if self.repository._secret_like(stream.read(1_000_000)):
                return "credential retained privately at source; cannot adopt into research Git"
        return None

    def _normalize_layout(
        self, data: dict, *, root: Path | None = None, workspace_id: str = PRIMARY
    ) -> None:
        import yaml

        from app.services.project_repository import _node_write_rules

        root = root or self.root
        policy_path = root / "access/nodes.yaml"
        policy = yaml.safe_load(policy_path.read_text()) or {}
        required = yaml.safe_load("nodes:\n" + _node_write_rules())["nodes"]
        required["knowledge"] = {"write": [".research/knowledge"]}
        nodes = policy.setdefault("nodes", {})
        changed = []
        if any(nodes.get(key) != value for key, value in required.items()):
            nodes.update(required)
            policy_path.write_text(yaml.safe_dump(policy, sort_keys=False))
            changed.append("access/nodes.yaml")
        changed.extend(self._import_envelopes(root, data, workspace_id))
        changed.extend(self._consolidate_research_state(root, data, workspace_id))
        if changed:
            for i in range(0, len(changed), 100):
                self.repository._git(root, "add", "--all", "--", *changed[i : i + 100])
            self.repository._git(
                root,
                "commit",
                "-m",
                "research: retain evidence in native records",
                "-m",
                f"Workspace-ID: {workspace_id}\nMigration: native-project-workspace",
            )

    def _adopt_native(self, data, sources):
        from app.services.project_repository import ledger_module

        ledger = ledger_module()
        target = ledger.workspace_store(self.root)
        candidates = {}
        for session_id, source, store in sources:
            for identity, head in store.heads(include_retired=True).items():
                candidates.setdefault(identity, []).append((session_id, source, store, head))
        changed = []
        for identity, choices in candidates.items():
            signatures = {
                json.dumps(self.repository._record_signature(c[3]), sort_keys=True) for c in choices
            }
            session_id, source, store, head = choices[0]
            current = target.head(identity)
            existing = self.repository._record_signature(current)
            accepted = self.repository._record_signature(head)
            body = store.abs_path(head)
            destination = self.root / self.repository._safe_relative_path(head.path)
            content_ok = head.retired or (
                body.is_file() and not body.is_symlink() and _hash_file(body) == head.sha256
            )
            can_adopt = (
                len(signatures) == 1 and content_ok and (existing is None or existing == accepted)
            )
            if (
                current is None
                and destination.exists()
                and (
                    destination.is_symlink()
                    or not destination.is_file()
                    or _hash_file(destination) != head.sha256
                )
            ):
                can_adopt = False
            if not can_adopt:
                data["migration"]["conflicts"].append(
                    {
                        "path": "record:" + identity,
                        "reason": (
                            "Native evidence identity differs; continue in its preserved workspace"
                        ),
                        "candidates": [{"workspace_id": _legacy_id(c[0])} for c in choices],
                    }
                )
                continue
            if not head.retired:
                record = self._snapshot(source)[head.path]
                self._materialize(head.path, record)
                changed.append(head.path)
            target.carry(
                [r for r in store.rows() if r.get("id") == identity],
                migration_source_workspace=_legacy_id(session_id),
            )
            changed.append(".research/ledger/records.jsonl")
        return list(dict.fromkeys(changed))

    def _import_envelopes(self, root, data, workspace_id):
        """Read September envelopes once; retain their identity/version/provenance.

        The native ledger becomes the sole live record. Original JSON files,
        version snapshots and freeze registers remain byte-for-byte evidence.
        """
        from app.services.project_repository import ledger_module

        ledger = ledger_module()
        from core.research_state_reader import metadata_of

        target = ledger.workspace_store(root)
        changed = []
        for path in sorted(root.glob("*/artifacts/*.json")):
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                continue
            try:
                original = json.loads(path.read_text())
            except (ValueError, OSError):
                continue
            if (
                not isinstance(original, dict)
                or not all(k in original for k in ("type", "name", "content"))
                or not isinstance(original["content"], str)
            ):
                continue
            identity = path.stem
            if target.head(identity) is not None:
                continue
            self._snapshot(path.parent)
            versions = []
            for item in [*sorted((path.parent / ".versions").glob(path.stem + "@v*.json")), path]:
                try:
                    record = json.loads(item.read_text())
                    if not isinstance(record, dict) or not isinstance(record.get("content"), str):
                        continue
                    versions.append(
                        (
                            int(record.get("version") or metadata_of(record).get("version") or 1),
                            record,
                            item,
                        )
                    )
                except (OSError, ValueError, TypeError):
                    continue
            if not versions:
                continue
            versions = list(
                {
                    v: (v, record, item) for v, record, item in sorted(versions, key=lambda x: x[0])
                }.values()
            )
            directory = root / LAYOUT_ALIASES.get(path.parts[-3], path.parts[-3])
            relative, body = target.write_target(
                artifact_id=identity,
                artifact_type=original["type"],
                content=original["content"],
                directory=directory,
            )
            rows = []
            for version, record, original_path in versions:
                content = record["content"]
                digest = hashlib.sha256(content.encode()).hexdigest()
                blob = self.directory / "archive/blobs" / digest[:2] / digest[2:]
                if not blob.exists():
                    blob.parent.mkdir(parents=True, exist_ok=True)
                    blob.write_bytes(content.encode())
                    blob.chmod(0o600)
                metadata = metadata_of(record)
                provenance = metadata_of({"metadata": record.get("provenance")})
                row = {
                    "event": "save",
                    "id": identity,
                    "type": record["type"],
                    "name": record["name"],
                    "path": relative,
                    "version": version,
                    "sha256": digest,
                    "created_at": record.get("created_at", ""),
                    "provenance": provenance,
                    "produced_by_node_type": record.get("produced_by_node_type")
                    or provenance.get("by_node_type")
                    or provenance.get("produced_by_node_type", ""),
                    "produced_by_run_id": record.get("produced_by_run_id")
                    or provenance.get("by_run_id")
                    or provenance.get("produced_by_run_id", ""),
                    "metadata": {
                        k: v for k, v in metadata.items() if k not in ledger.FREEZE_OWNED_METADATA
                    },
                    "migration_source_path": str(original_path),
                    "migration_source_sha256": _hash_file(original_path),
                }
                if record.get("amendment"):
                    row["amendment"] = record["amendment"]
                rows.append(row)
                if metadata.get("frozen"):
                    rows.append(
                        {
                            "event": "freeze",
                            "id": identity,
                            "path": relative,
                            "version": version,
                            "sha256": digest,
                            "frozen_at": metadata.get("frozen_at", ""),
                            "metadata_patch": metadata,
                            "by_node": "workspace_migration",
                            "by_run": "",
                        }
                    )
            if body.exists() and body.read_text() != versions[-1][1]["content"]:
                data["migration"]["conflicts"].append(
                    {
                        "path": "record:" + identity,
                        "reason": (
                            "Native body differs from legacy evidence; preserve both workspaces"
                        ),
                        "candidates": [],
                    }
                )
                continue
            body.parent.mkdir(parents=True, exist_ok=True)
            body.write_text(versions[-1][1]["content"])
            target.carry(rows, migration_source_workspace=workspace_id)
            changed.extend([relative, ".research/ledger/records.jsonl"])
        return list(dict.fromkeys(changed))

    def _consolidate_research_state(self, root, data, workspace_id):
        """Continue old vN identities through the single native research-state head.

        Original identities and envelopes remain addressable. Canonical rows name
        their exact source identity, ledger version and hash; semantic v25 becomes
        canonical v25, so the next ordinary Analysis update produces v26.
        """
        from core.naming import canonical_node_type
        from core.research_state_reader import HEAD_STEM, version_of

        from app.services.project_repository import ledger_module

        ledger = ledger_module()
        store = ledger.workspace_store(root)
        if store.head(HEAD_STEM) is not None:
            return []
        fragments = [
            head
            for head in store.heads().values()
            if head.artifact_type == "research_state"
            and head.artifact_id.startswith("research_state__v")
            and canonical_node_type(head.produced_by_node_type) == "analysis"
        ]
        if not fragments:
            return []
        versions = {}
        for head in fragments:
            for record in store.versions(head.artifact_id):
                version = version_of(record)
                if version < 1:
                    continue
                previous = versions.get(version)
                if previous and previous[1]["content_hash"] != record["content_hash"]:
                    data["migration"]["conflicts"].append(
                        {
                            "path": "record:" + HEAD_STEM,
                            "reason": (
                                "Legacy research states disagree at the same version; preserved "
                                "identities require review"
                            ),
                            "candidates": [
                                {"workspace_id": workspace_id, "artifact_id": h.artifact_id}
                                for h in fragments
                            ],
                        }
                    )
                    return []
                if hashlib.sha256(record["content"].encode()).hexdigest() != record["content_hash"]:
                    raise ValueError(
                        f"Cannot retrieve legacy research state {head.artifact_id} v{version}"
                    )
                versions[version] = (head, record)
        if not versions:
            return []
        newest = versions[max(versions)][1]
        relative, body = store.write_target(
            artifact_id=HEAD_STEM,
            artifact_type="research_state",
            content=newest["content"],
            directory=root / "plan",
        )
        if body.exists() and body.read_text() != newest["content"]:
            raise ValueError("Canonical research state body conflicts with preserved evidence")
        rows = []
        for version, (head, record) in sorted(versions.items()):
            digest = record["content_hash"]
            blob = self.directory / "archive/blobs" / digest[:2] / digest[2:]
            if not blob.exists():
                blob.parent.mkdir(parents=True, exist_ok=True)
                blob.write_bytes(record["content"].encode())
                blob.chmod(0o600)
            source_version = record["version"]
            row = next(
                row
                for row in store.rows()
                if row.get("event") == "save"
                and row.get("id") == head.artifact_id
                and row.get("version") == source_version
            )
            lineage = {"artifact_id": head.artifact_id, "version": source_version, "sha256": digest}
            rows.append(
                {
                    **row,
                    "id": HEAD_STEM,
                    "name": "research_state",
                    "path": relative,
                    "version": version,
                    "metadata": {**row.get("metadata", {}), "version": version},
                    "migration_source_record": lineage,
                }
            )
            for freeze in store.rows():
                if (
                    freeze.get("event") == "freeze"
                    and freeze.get("id") == head.artifact_id
                    and freeze.get("version") == source_version
                ):
                    rows.append(
                        {
                            **freeze,
                            "id": HEAD_STEM,
                            "path": relative,
                            "version": version,
                            "migration_source_record": lineage,
                        }
                    )
        body.parent.mkdir(parents=True, exist_ok=True)
        body.write_text(newest["content"])
        store.carry(rows, migration_source_workspace=workspace_id)
        return [relative, ".research/ledger/records.jsonl"]

    def _materialize(self, relative: str, record: dict | None, *, root: Path | None = None) -> None:
        root = root or self.root
        target = root / self.repository._safe_relative_path(relative)
        if not target.resolve(strict=False).is_relative_to(root.resolve()):
            raise ValueError(f"Workspace target escaped project: {relative}")
        if record is None:
            target.unlink(missing_ok=True)
            return
        if "sha256" not in record:
            raise ValueError(f"Cannot materialize a symlink as a research file: {relative}")
        digest = record["sha256"]
        blob = self.directory / "archive" / "blobs" / digest[:2] / digest[2:]
        if _hash_file(blob) != digest:
            raise ValueError(f"Research archive blob failed verification: {digest}")
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
        try:
            shutil.copyfile(blob, temporary)
            temporary.chmod(record["mode"])
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

    def bind(self, session_id: str, workspace_id: str | None = None, *, selection=None) -> dict:
        data = self.ensure()
        existing = data["sessions"].get(session_id)
        if not selection and existing is not None and (
            workspace_id is None or existing["workspace_id"] == workspace_id
        ):
            self._verify_preserved_checkout(data, session_id)
            self.descriptor(data["workspaces"][existing["workspace_id"]])
            return existing
        with self.repository._project_lock(self.project_id):
            data = self._checked(self.read())
            return self._bind_locked(data, session_id, workspace_id, selection)

    def _bind_locked(self, data, session_id, workspace_id, selection):
        """Use one catalogue snapshot and one publication under the project lock."""
        self._verify_preserved_checkout(data, session_id)
        binding = data["sessions"].get(session_id)
        if selection:
            auto = data["automatic"][session_id]
            if auto.get("applied") == selection["command_id"]:
                if (binding or {}).get("workspace_id") != workspace_id:
                    raise ResearchWorkspaceConflictError("Workspace changed after selection")
                return binding
            if (binding or {}).get("workspace_id") != selection["current"]:
                raise ResearchWorkspaceConflictError("Workspace changed during selection")
        if binding is not None and workspace_id is None:
            return binding
        if workspace_id is None and self.pending(data, session_id):
            raise ResearchWorkspaceConflictError("An automatic session needs an explicit target")
        key = workspace_id or data["active"]
        if key not in data["workspaces"]:
            raise ValueError(f"Unknown research workspace: {key}")
        if data["workspaces"][key].get("unavailable"):
            raise ResearchWorkspaceConflictError(
                "Restore the preserved workspace location before continuing its research"
            )
        binding = {
            "workspace_id": key,
            "runtime_path": (binding or {}).get("runtime_path")
            or str(self.new_runtime_path(session_id)),
        }
        for actor, previous in data["sessions"].items():
            if (
                actor != session_id
                and Path(previous["runtime_path"]).resolve()
                == Path(binding["runtime_path"]).resolve()
            ):
                raise ResearchWorkspaceConflictError(
                    "Conversation runtime already belongs to another session; refusing an"
                    " identity collision"
                )
        from app.services.harness_imports import harness_module

        harness_module("shared.lib.private_files").mkdir_private(Path(binding["runtime_path"]))
        if not selection or selection["current"] != key:
            self._normalize_layout(
                data, root=Path(data["workspaces"][key]["path"]), workspace_id=key
            )
        if key.startswith("legacy-"):
            source = Path(data["workspaces"][key]["path"])
            self._seed_legacy_knowledge(source, source, key)
        self.descriptor(data["workspaces"][key])
        data["sessions"][session_id] = binding
        if selection:
            workspace = data["workspaces"][key]
            if selection.get("direction_changes"):
                if workspace.get("direction_changes", []) != selection["previous_direction"]:
                    raise ResearchWorkspaceConflictError("Study direction changed during selection")
                workspace["direction_changes"] = selection["direction_changes"]
            if (selection.get("objective")
                    and workspace.get("creation_request") == selection["command_id"]):
                workspace["objective"] = selection["objective"]
            auto["applied"] = selection["command_id"]
            # Only publish this binding after the complete input batch has been
            # checked and committed. Failed writes never consume pending IDs.
            with self.repository.attach_staged(data, session_id, key, selection):
                _atomic_json(self.path, data)
        else:
            _atomic_json(self.path, data)
        return binding

    def _verify_preserved_checkout(self, data: dict, session_id: str) -> None:
        """Check the immutable adoption receipt and both sides of Git's link.

        A relocated installation retains the old absolute path in its archive.
        Never reconstruct a checkout from that address, or overwrite later edits.
        """
        binding = data["sessions"].get(session_id)
        source = data["workspaces"].get(_legacy_id(session_id))
        if (not binding or binding.get("workspace_id") != PRIMARY or not source
                or source.get("unavailable") or not source.get("legacy_snapshot")):
            return
        path = Path(source["path"])
        try:
            digest = source["legacy_snapshot"]
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(c not in "0123456789abcdef" for c in digest)):
                raise ValueError("Invalid archive identifier")
            archive = self.directory / "archive" / "snapshots" / f"{digest}.json"
            info = archive.stat()
            stamp = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            branch = f"session/{session_id}"
            if (archive.is_symlink() or _snapshot_identity(archive, stamp)
                    != (digest, session_id, branch, path.name)):
                raise ValueError("Legacy snapshot mismatch")
            marker = path / ".git"
            prefix, separator, target = marker.read_text(encoding="utf-8").strip().partition(": ")
            metadata = (path / target).resolve(strict=True)
            if (prefix != "gitdir" or not separator or marker.is_symlink()
                    or metadata.parent != self.git_dir / "worktrees"):
                raise ValueError("Invalid legacy Git worktree link")
            common = metadata / (metadata / "commondir").read_text(encoding="utf-8").strip()
            back = metadata / (metadata / "gitdir").read_text(encoding="utf-8").strip()
            head = (metadata / "HEAD").read_text(encoding="utf-8").strip()
            if (common.resolve() != self.git_dir or back.resolve() != marker.resolve()
                    or head != "ref: refs/heads/" + branch):
                raise ValueError("Legacy checkout belongs to a different Git workspace")
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            raise WorkspaceCatalogueError(self.path, session=session_id) from exc

    def matches_recorded_worktree(self, data: dict, session_id: str, recorded: Path) -> bool:
        """Validate a bound session's historical Git address without changing its binding.

        Adoption keeps the old checkout and its runs, while new writes use primary.
        A later revision may have already recorded the new workspace in SQLite.
        Only the catalogue that performed adoption can identify the previous address.
        """
        binding = data.get("sessions", {}).get(session_id)
        if not binding:
            return False
        key = binding["workspace_id"]
        workspace = data["workspaces"].get(key)
        if (
            data.get("project_id") != self.project_id
            or not workspace
            or workspace.get("id") != key
        ):
            return False
        current = Path(workspace["path"]).resolve()
        if key == PRIMARY and current != self.root.resolve():
            return False
        if recorded == current:
            self._verify_preserved_checkout(data, session_id)
            return True
        if key != PRIMARY:
            return False

        source_id = _legacy_id(session_id)
        source = data["workspaces"].get(source_id)
        if (
            not source
            or source.get("unavailable")
            or source.get("id") != source_id
            or source.get("branch") != f"session/{session_id}"
        ):
            return False
        snapshot = source.get("legacy_snapshot")
        migration = data.get("migration")
        sources = migration.get("sources") if isinstance(migration, dict) else None
        if not isinstance(snapshot, str) or not snapshot or not isinstance(sources, list):
            return False
        if not any(
            isinstance(entry, dict)
            and entry.get("workspace_id") == source_id
            and entry.get("snapshot") == snapshot
            for entry in sources
        ):
            return False

        origin = Path(source["path"])
        if origin.resolve() != recorded:
            return False
        self._verify_preserved_checkout(data, session_id)
        # Use the layout chosen at adoption. A chat may never have run, and
        # creating or removing a directory afterwards must not change its owner.
        runtime = Path(binding["runtime_path"]).resolve()
        return any(runtime == path.resolve() for path in self._legacy_runtime_paths(origin))

    def workspace(self, session_id: str) -> dict:
        data = self._checked(self.read())
        if data:
            self._verify_preserved_checkout(data, session_id)
            if self.pending(data, session_id):
                raise ResearchWorkspaceConflictError("Research workspace has not been selected")
            key = data["sessions"].get(session_id, {}).get("workspace_id", data["active"])
            return data["workspaces"][key]
        # Git's worktree metadata is an address index. Reading it does not
        # spawn Git or take a mutation lock on an API event-loop thread.
        wanted = "ref: refs/heads/session/" + session_id
        for metadata in (self.git_dir / "worktrees").glob("*"):
            try:
                if (metadata / "HEAD").read_text().strip() != wanted:
                    continue
                path = self._legacy_checkout(Path((metadata / "gitdir").read_text().strip()).parent)
                return {
                    "id": _legacy_id(session_id),
                    "path": str(path),
                    "branch": "session/" + session_id,
                    "base_commit": None,
                }
            except FileNotFoundError:
                continue
        return {"id": PRIMARY, "path": str(self.root), "branch": "main", "base_commit": None}

    def runtime_path(self, session_id: str) -> Path:
        data = self._checked(self.read())
        if data:
            self._verify_preserved_checkout(data, session_id)
        binding = data.get("sessions", {}).get(session_id)
        if binding is not None:
            return Path(binding["runtime_path"])
        if self.pending(data, session_id):
            return self.new_runtime_path(session_id)
        workspace = self.workspace(session_id)
        if workspace["id"].startswith("legacy-"):
            return self._legacy_runtime(Path(workspace["path"]))
        return self.new_runtime_path(session_id)

    def new_runtime_path(self, session_id: str) -> Path:
        from app.services.project_repository import _worktree_dir_name

        sid = self.repository._safe_id(session_id, "session id")
        worktrees = self.repository.owned_worktrees(self.project_id)
        target = worktrees / "runtime" / _worktree_dir_name(sid) / "runs"
        if target.resolve() != target:
            raise WorkspaceCatalogueError(self.path)
        return target

    def profile(self, initial: dict | None = None) -> dict:
        data = self.ensure()
        if initial is None:
            return data["profile"]
        with self.repository._project_lock(self.project_id):
            data = self.read()
            for key, value in initial.items():
                data["profile"].setdefault(key, value)
            _atomic_json(self.path, data)
            return data["profile"]

    def update_profile(self, changes: dict) -> dict:
        self.ensure()
        with self.repository._project_lock(self.project_id):
            data = self.read()
            data["profile"].update(changes)
            _atomic_json(self.path, data)
            return data["profile"]

    @staticmethod
    def pending(data: dict, session_id: str) -> bool:
        return session_id in data.get("automatic", {}) and session_id not in data.get("sessions", {})

    def register_automatic(self, session_id: str) -> None:
        """Reserve a conversation. Missing bindings are never an implicit grant to active."""
        self.ensure()
        with self.repository._project_lock(self.project_id):
            data = self._checked(self.read())
            self.new_runtime_path(session_id)  # validate the identifier and its runtime address
            data.setdefault("automatic", {}).setdefault(session_id, {})
            _atomic_json(self.path, data)

    @staticmethod
    def _created_for(data: dict, request_id: str) -> dict | None:
        return next((w for w in data["workspaces"].values()
                     if w.get("creation_request") == request_id), None)

    def _publish_creation(self, data, workspace, session_id, selection):
        if session_id is None and selection is None:
            _atomic_json(self.path, data)
        else:
            if (not session_id or not selection
                    or workspace.get("creation_request") != selection["command_id"]):
                raise ResearchWorkspaceConflictError("Creation does not belong to this selection")
            self._bind_locked(data, session_id, workspace["id"], selection)
        return workspace

    def create_empty(
        self, *, title: str, request_id: str, owner_id: str, lang: str,
        session_id: str | None = None, selection: dict | None = None,
    ) -> dict:
        """Build a fresh tree from the same trusted scaffold as project initialization."""
        import tempfile

        self.ensure()
        repo = self.repository
        with repo._project_lock(self.project_id):
            data = self._checked(self.read())
            if existing := self._created_for(data, request_id):
                if selection:
                    return self._publish_creation(data, existing, session_id, selection)
                return existing
            # Claim the platform's blank primary at most once. Existing projects,
            # including ignored local research files, are never assumed blank.
            template = self.directory / "template-head"
            primary = data["workspaces"][PRIMARY]
            if (not data["sessions"] and len(data["workspaces"]) == 1
                    and not primary.get("creation_request") and not data["migration"]["conflicts"]
                    and template.is_file() and template.resolve() == template
                    and template.read_text().strip() == repo._git(self.root, "rev-parse", "HEAD")):
                status = repo._git(self.root, "status", "--porcelain", "--ignored", "--untracked-files=all", "-z")
                if set(status.split("\0")) <= {"", "!! " + WORKSPACE_FILE}:
                    primary.update(title=title, creation_request=request_id)
                    return self._publish_creation(data, primary, session_id, selection)
            # An alternate index avoids touching the primary checkout, even when dirty.
            with tempfile.TemporaryDirectory(dir=self.directory) as temporary:
                scratch = Path(temporary)
                tree_dir = scratch / "tree"
                tree_dir.mkdir()
                repo.write_research_template(tree_dir, project_id=self.project_id, name=title,
                    description=None, research_domain=None, lang=lang, owner_id=owner_id)
                env = {"GIT_DIR": str(self.git_dir), "GIT_WORK_TREE": str(tree_dir),
                       "GIT_INDEX_FILE": str(scratch / "index")}
                repo._git(tree_dir, "add", "--all", "--force", env=env)
                tree = repo._git(tree_dir, "write-tree", env=env)
                base = repo._git(self.root, "commit-tree", tree, "-m", "research: new independent study")
            return self._checkout(data, source_id=None, title=title, base=base,
                                  request_id=request_id, ledger=None,
                                  session_id=session_id, selection=selection)

    def create(
        self, *, source_id: str, title: str, request_id: str | None = None,
        session_id: str | None = None, selection: dict | None = None,
    ) -> dict:
        self.ensure()
        with self.repository._project_lock(self.project_id), self.quiescent(source_id):
            data = self._checked(self.read())
            if request_id and (existing := self._created_for(data, request_id)):
                if selection:
                    return self._publish_creation(data, existing, session_id, selection)
                return existing
            if selection:
                # The fork inherits this source's names. Refuse collisions before
                # taking a snapshot, making a branch or publishing a candidate.
                self.repository.prepare_staged(data, session_id, source_id, selection)
            source = data["workspaces"][source_id]
            source_path = Path(source["path"])
            links, ledger = self._assert_snapshot_safe(source_path)
            versions = source_path / ".research/runtime/record-versions"
            if versions.is_dir():
                self._snapshot(versions)
            base = self.repository._git(source_path, "rev-parse", "HEAD")
            if links or ledger or self.repository._worktree_has_blocking_changes(source_path):
                # Capture the actual working files with a private index. The
                # source HEAD, index, staged edits and dirty files stay intact.
                index = self.directory / f"branch-index-{uuid4().hex}"
                env = {"GIT_INDEX_FILE": str(index)}
                try:
                    self.repository._git(source_path, "read-tree", "HEAD", env=env)
                    excludes = [f":(exclude){_LEDGER}"] if ledger else []
                    self.repository._git(source_path, "add", "--all", "--", ".", *excludes, env=env)
                    if links:
                        self._copy_link_targets(source_path, env, links)
                    tree = self.repository._git(source_path, "write-tree", env=env)
                    base = self.repository._git(
                        source_path,
                        "commit-tree",
                        tree,
                        "-p",
                        base,
                        "-m",
                        f"research: capture branch starting state\n\nWorkspace-ID: {source_id}",
                    )
                finally:
                    index.unlink(missing_ok=True)
            return self._checkout(data, source_id=source_id, title=title, base=base,
                                  request_id=request_id, ledger=ledger,
                                  session_id=session_id, selection=selection)

    def _checkout(self, data, *, source_id, title, base, request_id, ledger, session_id, selection):
        key = uuid4().hex
        branch = f"workspace/{key}"
        path = self.repository.owned_worktrees(self.project_id) / "workspaces" / key
        if path.resolve() != path:
            raise WorkspaceCatalogueError(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.repository._git(self.root, "worktree", "add", "-b", branch, str(path), base)
            self.repository._configure_identity(path)
            workspace = {
                "id": key,
                "title": title,
                "path": str(path),
                "branch": branch,
                "base_commit": base,
                **({"source_workspace_id": source_id} if source_id else {}),
                **({"creation_request": request_id} if request_id else {}),
            }
            if ledger:
                # Keep large history in the existing verified archive, outside Git's blob limit.
                self._materialize(_LEDGER, ledger, root=path)
                workspace["ledger_snapshot"] = ledger
            data["workspaces"][key] = workspace
            source_descriptor = Path(data["workspaces"][source_id]["path"]) / WORKSPACE_FILE if source_id else None
            if source_descriptor and not (
                source_descriptor.exists()
                and json.loads(source_descriptor.read_text()).get("layout_version") == 2
            ):
                self._normalize_layout(data, root=path, workspace_id=key)
            if source_id and source_id.startswith("legacy-"):
                self._seed_legacy_knowledge(source_descriptor.parents[1], path, key)
            self._isolate_review_queue(path, key)
            self.descriptor(workspace)
            from app.services.project_repository import _materials_if_available

            materials = _materials_if_available()
            if materials is not None and not selection:
                materials.materialize(path)
            self._publish_creation(data, workspace, session_id, selection)
        except Exception:
            # This random branch is private until the catalogue write succeeds.
            self.repository._git(
                self.root, "worktree", "remove", "--force", str(path), check=False,
            )
            self.repository._git(self.root, "branch", "-D", branch, check=False)
            raise
        return workspace

    def _isolate_review_queue(self, root: Path, workspace_id: str) -> None:
        """A fork inherits research, never open reviews or skill activation rights."""
        relative = ".research/knowledge/kb_proposals.jsonl"
        path = root / relative
        if not path.is_file():
            return
        kept = []
        original = path.read_bytes()
        for line in original.splitlines(keepends=True):
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("status", "pending") != "pending" and (
                row.get("proposal_type") != "skill_candidate"
            ):
                kept.append(line)
        filtered = b"".join(kept)
        if filtered == original:
            return
        # This worktree is private until its descriptor and catalogue are published.
        path.write_bytes(filtered)
        self.repository._git(root, "add", "--", relative)
        self.repository._git(
            root,
            "commit",
            "-m",
            "research: leave source reviews and skill decisions in their own workspace",
            "-m",
            f"Workspace-ID: {workspace_id}",
        )

    def _contains_credentials(self, path: Path, *, scan_all: bool) -> bool:
        with path.open("rb") as stream:
            if not scan_all:
                return self.repository._secret_like(stream.read(1_000_000))
            overlap = b""
            while chunk := stream.read(999_936):
                if self.repository._secret_like(overlap + chunk):
                    return True
                overlap = chunk[-64:]
        return False

    def _copy_link_targets(self, source: Path, env: dict, links: dict[str, str]) -> None:
        """Copy already reviewed Git blobs, never follow a link into the host filesystem."""
        staged = {}
        for entry in self.repository._git(source, "ls-files", "--stage", "-z", env=env).split("\0"):
            if entry:
                meta, name = entry.split("\t", 1)
                mode, oid, _ = meta.split()
                if mode in {"100644", "100755"}:
                    staged[name] = (mode, oid)
        for name, target in links.items():
            mode, oid = staged[target]
            self.repository._git(
                source, "update-index", "--add", "--cacheinfo", mode, oid, name, env=env,
            )

    def _assert_snapshot_safe(self, source: Path) -> tuple[dict[str, str], dict | None]:
        from app.config import settings

        limit = settings.project_git_max_blob_bytes
        regular = set()
        links = {}
        oversized, unsafe, private = [], [], []
        ledger = None
        files = self.repository._git(
            source, "ls-files", "--cached", "--others", "--exclude-standard", "-z"
        )
        for relative in sorted(set(files.split("\0")) - {""}):
            path = source / relative
            # A tracked directory may have been replaced by a link since the last commit.
            if any((source / parent).is_symlink() for parent in reversed(Path(relative).parents)):
                unsafe.append(relative)
                continue
            if path.is_symlink():
                raw = os.readlink(path)
                if Path(raw).is_absolute() or PureWindowsPath(raw).anchor:
                    unsafe.append(relative)
                    continue
                target = Path(os.path.normpath(Path(relative).parent / raw))
                links[relative] = target.as_posix()
                continue
            if not path.is_file():
                continue
            large = path.stat().st_size > limit
            if large and relative != _LEDGER:
                oversized.append(relative)
                continue
            if self._contains_credentials(path, scan_all=large):
                private.append(relative)
                continue
            if large:
                ledger = self._archive_file(path)
            else:
                regular.add(relative)

        for name, target in links.items():
            if target not in regular or target.startswith(".research/"):
                unsafe.append(name)
                continue
            try:
                if (source / name).resolve(strict=True) == (source / target).resolve(strict=True):
                    continue
            except (OSError, RuntimeError):
                pass
            unsafe.append(name)

        def examples(paths):
            return ", ".join(repr(name[:160]) for name in paths[:3])

        zh, en = [], []
        if oversized:
            size = readable_size(limit)
            zh.append(f"{len(oversized)} 个文件超过 {size}（{examples(oversized)}）。"
                      "请将大文件移至工作区外，作为项目材料上传后通过 sources/ 引用。")
            en.append(f"{len(oversized)} files exceed {size} ({examples(oversized)}). "
                      "Move them outside the workspace, upload as materials and refer to sources/.")
        if unsafe:
            zh.append(f"{len(unsafe)} 个链接无法安全复制（{examples(unsafe)}）。"
                      "请改用指向工作区内已纳入快照的普通文件的相对链接，或移走链接。")
            en.append(f"{len(unsafe)} unsafe links ({examples(unsafe)}). "
                      "Use relative links to files included in the snapshot or remove them.")
        if private:
            zh.append(f"请移除 {len(private)} 个文件中的疑似私密凭据（{examples(private)}）。")
            en.append(f"Remove credentials from {len(private)} files ({examples(private)}).")
        if zh:
            raise SnapshotBlockedError(" ".join(zh), en=" ".join(en))
        return links, ledger

    @contextmanager
    def quiescent(self, workspace_id: str):
        """A short snapshot/publish transaction, never a long-running job lease."""
        import yaml

        from app.services.project_repository import _the_file_lock

        data = self.read()
        workspace = data["workspaces"][workspace_id]
        root = Path(workspace["path"])
        policy = yaml.safe_load((root / "access/nodes.yaml").read_text()) or {}
        owners = {
            str(path) for node in policy.get("nodes", {}).values() for path in node.get("write", [])
        }
        filelock = _the_file_lock()
        with ExitStack() as stack:
            from app.services.harness_imports import harness_module

            locks = harness_module("core.workspace_runtime").locks_for(root)
            locks.mkdir(parents=True, exist_ok=True)
            gate = stack.enter_context((locks / ".workspace-gate").open("a+"))
            try:
                filelock.acquire(gate, blocking=False)
            except OSError as exc:
                raise SnapshotBusyError() from exc
            stack.callback(filelock.release, gate)
            paths = (
                set(locks.glob("*.lock"))
                | set((locks / "artifacts").glob("*.lock"))
                | {
                    locks / (hashlib.sha256(owner.encode()).hexdigest() + ".lock")
                    for owner in owners
                }
            )
            for path in sorted(paths):
                handle = stack.enter_context(path.open("a+"))
                try:
                    filelock.acquire(handle, blocking=False)
                except OSError as exc:
                    raise SnapshotBusyError() from exc
                stack.callback(filelock.release, handle)
            yield

    def activate(self, workspace_id: str) -> dict:
        self.ensure()
        with self.repository._project_lock(self.project_id):
            data = self.read()
            if workspace_id not in data["workspaces"]:
                raise ValueError(f"Unknown research workspace: {workspace_id}")
            data["active"] = workspace_id
            _atomic_json(self.path, data)
            return data["workspaces"][workspace_id]

    def resolve_conflict(self, relative: str, source_id: str) -> dict:
        self.ensure()
        if "/artifacts/" in relative or relative.startswith(("record:", ".research/knowledge/")):
            raise ResearchWorkspaceConflictError(
                "Evidence bundle conflicts must be continued in their preserved "
                "workspace. Select that workspace and create an independent branch; "
                "artifact versions and freeze ledgers cannot be mixed file by file."
            )
        with self.repository._project_lock(self.project_id), self.quiescent(PRIMARY):
            data = self.read()
            conflict = next(c for c in data["migration"]["conflicts"] if c["path"] == relative)
            choice = next(c for c in conflict["candidates"] if c["workspace_id"] == source_id)
            blocked = self._archive_only(relative, choice["record"])
            if blocked:
                raise ValueError(blocked)
            target = self.root / self.repository._safe_relative_path(relative)
            current = _hash_file(target) if target.is_file() else None
            if current != conflict["current_hash"]:
                raise ValueError("Research changed since this migration conflict was recorded")
            self._materialize(relative, choice["record"])
            self.repository._git(self.root, "add", "--all", "--", relative)
            self.repository._git(
                self.root,
                "commit",
                "-m",
                f"research: resolve preserved version of {relative}",
                "-m",
                f"Workspace-ID: primary\nSource-Workspace: {source_id}",
            )
            data["migration"]["conflicts"].remove(conflict)
            _atomic_json(self.path, data)
            return {"path": relative, "source_workspace_id": source_id}
