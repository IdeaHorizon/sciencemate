"""Run local commands on disposable copies and publish only the named project files."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unicodedata
from uuid import uuid4

from core.kb_history import atomic_write
from core.project_workspace import ProjectWorkspaceError, ordinary_workspace_file, run_scratch_directory
from core.workspace_runtime import locks_for
from shared.lib import filelock
from shared.lib.filesystem import open_regular_input


def _paths(values):
    if not isinstance(values, list):
        raise ProjectWorkspaceError("Expected an array of project-relative filenames")
    names = []
    for name in values:
        if (not isinstance(name, str) or not name or Path(name).is_absolute()
                or any(part in {"", ".", ".."} for part in name.split("/")) or "\\" in name):
            raise ProjectWorkspaceError(f"Expected a project-relative filename: {name!r}")
        names.append(name)
    return list(dict.fromkeys(names))


def _snapshot(path, copy=None):
    """Capture and fingerprint the same open file, including its executable permissions."""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(entry.st_mode):
        raise ProjectWorkspaceError(f"Expected a regular file: {path.name}")
    digest = hashlib.sha256()
    with os.fdopen(open_regular_input(path), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not os.path.samestat(before, entry):
            raise ProjectWorkspaceError(f"File changed while opening it: {path.name}")
        with copy.open("wb") if copy else contextlib.nullcontext() as output:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                if output:
                    output.write(chunk)
            if output:
                output.flush()
                os.fsync(output.fileno())
        after = os.fstat(stream.fileno())
    if ((before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
            (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise ProjectWorkspaceError(f"File changed while reading it: {path.name}")
    return {"sha256": digest.hexdigest(), "mode": stat.S_IMODE(before.st_mode) & 0o777}


def _output(state, root, name):
    from core.sandbox import delivery_path_authorized
    from core.side_effect_contract import promised_read_only, refuse_user_source_write

    target = root / name
    refuse_user_source_write(promised_read_only(state), name)
    if not ordinary_workspace_file(root, target):
        raise ProjectWorkspaceError(
            f"Protected or redirected workspace output: {name}. New ordinary files can be published "
            "under a project-relative path such as results/summary.csv. Existing research records are "
            "edited by their owning node."
        )
    if not delivery_path_authorized(state, root, target):
        raise ProjectWorkspaceError(f"Workspace output lacks a writable grant: {name}")
    return target


def _owner(state):
    identity = [str(Path(state.root).resolve()), state.project_id, state.run_id]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


@contextlib.contextmanager
def _journal(root):
    control = locks_for(root) / "workspace-files"
    control.mkdir(parents=True, exist_ok=True)
    with (control / "publication.lock").open("a+b") as lock:
        filelock.acquire(lock)
        try:
            yield control
        finally:
            filelock.release(lock)


def _read(path):
    return json.loads(path.read_bytes()) if path.is_file() else {}


def _store(path, value):
    atomic_write(path, json.dumps(value, sort_keys=True).encode())


@contextlib.contextmanager
def _parent_handle(directory):
    """Anchor renames and file creation to the checked directory through publication."""
    if os.name == "nt":
        if directory.resolve() != directory:
            raise ProjectWorkspaceError("Workspace directory was redirected")
        directory.mkdir(parents=True, exist_ok=True)
        yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(directory.anchor, flags)
    try:
        for part in directory.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=parent)
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, dir_fd=parent)
                child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent
    finally:
        os.close(parent)


def _replace(target, source, version, expected, temporary_name=None):
    """Replace exactly one directory entry after its starting version is checked."""
    with _parent_handle(target.parent) as parent:
        folder = target.parent if parent is None else Path()
        temporary = folder / (temporary_name or (".publish-" + uuid4().hex))
        name = folder / target.name
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as output, source.open("rb") as saved:
                shutil.copyfileobj(saved, output)
                output.flush()
                if hasattr(os, "fchmod"):
                    os.fchmod(output.fileno(), version["mode"])
                os.fsync(output.fileno())
            if parent is None:
                temporary.chmod(version["mode"])
            elif not os.path.samestat(os.fstat(parent), target.parent.stat()):
                raise ProjectWorkspaceError("Workspace directory changed during publication")
            if _snapshot(target) != expected:
                raise ProjectWorkspaceError(f"Workspace file changed before publication: {target.name}")
            if expected is None:
                os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            if parent is not None:
                os.fsync(parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)


def _recover(root, control):
    marker = control / "current.json"
    record = _read(marker)
    if not record:
        return
    archive = control / record["transaction"]
    if record["phase"] == "committed":
        receipt = control / "receipts" / record["owner"]
        saved = _read(receipt)
        saved.update({row["name"]: row["after"]["sha256"] for row in record["files"]})
        _store(receipt, saved)
    else:
        for i, row in reversed(list(enumerate(record["files"][:record["applying"]]))):
            target = root / row["name"]
            if target.parent.is_dir() and target.parent.resolve() == target.parent:
                with _parent_handle(target.parent) as parent:
                    temporary = target.parent / row["temporary"] if parent is None else row["temporary"]
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=parent)
            if row["before"] == row["after"]:
                continue
            if not ordinary_workspace_file(root, target) or _snapshot(target) != row["after"]:
                continue  # Another writer's current bytes remain theirs.
            if row["before"] is None:
                target.unlink()
            else:
                _replace(target, archive / str(i), row["before"], row["after"])
        for directory in record["new_parents"]:
            path = root / directory
            if path.resolve() == path:
                with contextlib.suppress(OSError):
                    path.rmdir()
    marker.unlink()
    shutil.rmtree(archive, ignore_errors=True)


def recover(state):
    """Recover an interrupted publication and restore the receipts for this run."""
    project = getattr(state, "project_worktree", None)
    if project is None or state.node_type not in {"orchestrator", "_orchestrator"}:
        return
    root = Path(project).resolve()
    if not (locks_for(root) / "workspace-files").is_dir():
        return
    with _journal(root) as control:
        _recover(root, control)
        receipts = _read(control / "receipts" / _owner(state))
        if receipts:
            current = state.hook_state.setdefault("_project_root_deliveries", {})
            for name, digest in receipts.items():
                if name not in current or (ordinary_workspace_file(root, root / name) and
                        (_snapshot(root / name) or {}).get("sha256") == digest):
                    current[name] = digest


async def execute(state, request, command):
    from core import cancellation

    if (state.node_type not in {"_orchestrator", "orchestrator"}
            or not state.hook_state.get("_deliverable_writes") or state.project_worktree is None):
        raise ProjectWorkspaceError("Workspace file execution requires a bound coordinator delivery grant")
    if not isinstance(request, dict) or set(request) - {"inputs", "outputs"}:
        raise ProjectWorkspaceError("workspace accepts inputs and outputs")
    root = Path(state.project_worktree).resolve()
    inputs = _paths(request.get("inputs", []))
    outputs = _paths(request.get("outputs", []))
    names = list(dict.fromkeys(inputs + outputs))
    if len({unicodedata.normalize("NFC", name).casefold() for name in names}) != len(names):
        raise ProjectWorkspaceError("Duplicate workspace file aliases")
    recover(state)
    scratch = run_scratch_directory(state)
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="work-", dir=scratch) as tmp:
        stage = Path(tmp) / "files"
        stage.mkdir()
        baseline = {}
        readonly = []
        for name in names:
            target = root / name
            if name in outputs:
                _output(state, root, name)
            if not ordinary_workspace_file(root, target, source=True):
                raise ProjectWorkspaceError(f"Unavailable project input: {name}")
            staged = stage / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            version = _snapshot(target, staged)
            baseline[name] = version
            if name in inputs and version is None:
                raise ProjectWorkspaceError(f"Missing project input: {name}")
            if version is not None:
                staged.chmod(version["mode"] if name in outputs else version["mode"] & 0o555)
                if name not in outputs:
                    readonly.append(staged)
        result = await command(stage, readonly)
        if result.get("status") != "success" or not outputs:
            return {**result, "published": []}
        with _journal(root) as control:
            _recover(root, control)
            rows = []
            missing_dirs = set()
            for name in names:
                target = root / name
                if name in outputs:
                    _output(state, root, name)
                if not ordinary_workspace_file(root, target, source=True) or _snapshot(target) != baseline[name]:
                    raise ProjectWorkspaceError(f"Workspace version conflict: {name}")
                if name not in outputs:
                    continue
                staged = stage / name
                if not ordinary_workspace_file(stage, staged, source=True) or not staged.is_file() or staged.stat().st_nlink != 1:
                    raise ProjectWorkspaceError(f"Command did not produce a regular output: {name}")
                rows.append({"name": name, "before": baseline[name], "after": _snapshot(staged),
                             "temporary": ".publish-" + uuid4().hex})
                parent = target.parent
                while parent != root and not parent.exists():
                    missing_dirs.add(parent.relative_to(root).as_posix())
                    parent = parent.parent
            archive = control / uuid4().hex
            archive.mkdir()
            marker = control / "current.json"
            record = {"transaction": archive.name, "owner": _owner(state), "phase": "pending",
                      "files": rows, "applying": 0, "new_parents": sorted(missing_dirs, key=lambda n: -len(Path(n).parts))}
            try:
                for i, row in enumerate(rows):
                    if row["before"] is not None and _snapshot(root / row["name"], archive / str(i)) != row["before"]:
                        raise ProjectWorkspaceError(f"Workspace version conflict: {row['name']}")
                _store(marker, record)
                for i, row in enumerate(rows, 1):
                    cancellation.check("workspace.publish")
                    name = row["name"]
                    target = _output(state, root, name)
                    record["applying"] = i
                    _store(marker, record)
                    if row["before"] != row["after"]:
                        _replace(target, stage / name, row["after"], row["before"], row["temporary"])
                cancellation.check("workspace.publish")
                _store(marker, {**record, "phase": "committed"})
            finally:
                _recover(root, control)
                if not marker.exists():
                    shutil.rmtree(archive, ignore_errors=True)
            delivered = {row["name"]: row["after"]["sha256"] for row in rows}
            state.hook_state.setdefault("_project_root_deliveries", {}).update(delivered)
        return {**result, "published": list(delivered)}
