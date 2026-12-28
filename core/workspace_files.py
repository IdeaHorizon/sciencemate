"""Run local commands on disposable copies and publish only the named project files."""
from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import unicodedata
from uuid import uuid4

from core import cancellation, materials
from core.kb_history import atomic_write
from core.project_workspace import ProjectWorkspaceError, ordinary_workspace_file, run_scratch_directory
from core.workspace_runtime import locks_for
from shared.lib import filelock
from shared.lib.filesystem import open_regular_input
from shared.lib.private_files import mkdir_private

_CANDIDATE_MANIFEST = ".workspace-candidates.json"
_INTERRUPTED = ContextVar("workspace_io_cancelled", default=None)


def _checkpoint(where):
    cancellation.check(where)
    stop = _INTERRUPTED.get()
    if stop is not None and stop.is_set():
        raise cancellation.RunCancelled(where)


async def _file_io(operation, *args, **kwargs):
    """Keep the event loop responsive, and never abandon a writer on cancellation."""
    stop = threading.Event()

    def work():
        token = _INTERRUPTED.set(stop)
        try:
            return operation(*args, **kwargs)
        finally:
            _INTERRUPTED.reset(token)

    task = asyncio.create_task(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        while not task.done():
            with contextlib.suppress(cancellation.RunCancelled, asyncio.CancelledError):
                await asyncio.shield(task)
        with contextlib.suppress(cancellation.RunCancelled, asyncio.CancelledError):
            task.result()
        raise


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


def _snapshot(path, copy=None, *, interruptible=False):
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
        cloned = copy and materials.clone_file_descriptor(stream.fileno(), copy)
        with copy.open("xb") if copy and not cloned else contextlib.nullcontext() as output:
            while chunk := stream.read(1024 * 1024):
                if interruptible:
                    _checkpoint("workspace.snapshot")
                digest.update(chunk)
                if output:
                    output.write(chunk)
            if output:
                output.flush()
                os.fsync(output.fileno())
            elif cloned:
                with copy.open("rb") as replica:
                    os.fsync(replica.fileno())
        after = os.fstat(stream.fileno())
    if ((before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
            (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            or not os.path.samestat(after, path.lstat())):
        raise ProjectWorkspaceError(f"File changed while reading it: {path.name}")
    return {"sha256": digest.hexdigest(), "mode": stat.S_IMODE(before.st_mode) & 0o777}


def _byte_pool(root):
    """Use the project's existing upload pool. CLI workspaces may lack Git."""
    if (root / ".git").exists():
        try:
            return materials.pool_root(root)
        except materials.MaterialError as exc:
            raise ProjectWorkspaceError(str(exc)) from exc
    return locks_for(root) / "workspace-files" / "objects"


def _object(pool, digest):
    if not isinstance(digest, str) or not materials._valid_digest(digest):
        raise ProjectWorkspaceError("Invalid workspace snapshot digest")
    path = materials._object_path(pool, digest)
    if path.resolve() != path or path.is_symlink():
        raise ProjectWorkspaceError("Workspace snapshot was redirected")
    return path


def _pin(pool, source, version):
    """Never link a user or command inode into the archive, even temporarily."""
    digest = version["sha256"]
    target = _object(pool, digest)
    if not target.exists() or target.lstat().st_nlink > 1:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as folder:
            private = Path(folder) / "sealed"

            def seal(path):
                observed = _snapshot(path, private, interruptible=True)
                if not observed or observed["sha256"] != digest:
                    raise ProjectWorkspaceError(f"Workspace version conflict: {source.name}")
                private.chmod(0o444)

            # Normal large copies run outside the lock. A legacy pool entry may
            # share the source inode: detaching it changes ctime for every reader.
            # Recheck, clone and detach those rare entries under the same lock.
            if not target.exists():
                seal(source)
            with materials.object_lock(pool, target):
                if not target.exists():
                    if not private.exists():
                        seal(source)
                    os.replace(private, target)
                    return
                if target.lstat().st_nlink > 1:
                    private.unlink(missing_ok=True)
                    seal(target)
                    os.replace(private, target)
                    return
    if (_snapshot(target, interruptible=True) or {}).get("sha256") != digest:
        raise ProjectWorkspaceError(f"Archived workspace version failed verification: {source.name}")


def _save_revision(root, versions):
    data = json.dumps(versions, sort_keys=True, separators=(",", ":")).encode()
    revision = hashlib.sha256(data).hexdigest()
    atomic_write(locks_for(root) / "workspace-files/revisions" / revision, data)
    return revision


def _past_inputs(root, request, inputs, mode):
    if "from_revision" not in request:
        return {}
    source = request["from_revision"]
    if (not isinstance(source, dict) or set(source) - {"id", "files"}
            or not isinstance(source.get("id"), str) or not materials._valid_digest(source["id"])
            or source.get("files", "inputs") not in ("inputs", "outputs", "previous")
            or not inputs or (request.get("outputs") and mode != "create")):
        raise ProjectWorkspaceError("Historical inputs require a revision id, named inputs and create-only outputs")
    record = locks_for(root) / "workspace-files/revisions" / source["id"]
    if not record.is_file() or record.resolve() != record:
        raise ProjectWorkspaceError("No such file revision in this workspace")
    data = record.read_bytes()
    if hashlib.sha256(data).hexdigest() != source["id"]:
        raise ProjectWorkspaceError("Workspace revision failed verification")
    versions = json.loads(data)[source.get("files", "inputs")]
    if any(name not in versions for name in inputs):
        raise ProjectWorkspaceError("Requested file was not recorded in this revision")
    return {name: versions[name] for name in inputs}


def staged_input_grants(stage, inputs, mechanism):
    """On allow-list filesystems place the read-only bytes outside the write grant.

    Landlock cannot express a read-only file beneath a parent where new siblings
    may be created. The relative link is disposable. Only the separate input
    directory is readable and its contents are never opened for write.
    """
    if mechanism != "landlock" or not inputs:
        return list(inputs), []
    fixed = stage.parent / "inputs"
    mkdir_private(fixed, exist_ok=False)
    for staged in inputs:
        saved = fixed / staged.relative_to(stage)
        saved.parent.mkdir(parents=True, exist_ok=True)
        staged.rename(saved)
        staged.symlink_to(os.path.relpath(saved, staged.parent))
    return [fixed], [fixed]


def _verify_staged_inputs(stage, readonly, versions):
    fixed = stage.parent / "inputs"
    if fixed.is_dir():
        for staged in readonly:
            relative = staged.relative_to(stage)
            saved = fixed / relative
            if (staged.parent.resolve() != staged.parent or not staged.is_symlink()
                    or staged.readlink() != Path(os.path.relpath(saved, staged.parent))
                    or staged.resolve() != saved or saved.resolve() != saved
                    or (_snapshot(saved, interruptible=True) or {}).get("sha256")
                    != versions[relative.as_posix()]["sha256"]):
                raise ProjectWorkspaceError(f"Staged input binding changed during computation: {staged.name}")


def _require_publication(state):
    from core.side_effect_contract import promised_read_only

    if promised_read_only(state):
        raise ProjectWorkspaceError("Read-only work cannot publish workspace outputs")


def _output(state, root, name):
    from core.sandbox import delivery_path_authorized

    target = root / name
    if not ordinary_workspace_file(root, target):
        raise ProjectWorkspaceError(
            f"Protected or redirected workspace output: {name}. New ordinary files can be published "
            "under a project-relative path such as results/summary.csv. Existing research records are "
            "edited by their owning node."
        )
    if not delivery_path_authorized(state, root, target):
        raise ProjectWorkspaceError(f"Workspace output lacks a writable grant: {name}")
    # Renaming over a file only requires directory permissions on POSIX.
    # Respect the original's own protection even for a fresh regeneration.
    if target.exists() and (not target.stat().st_mode & 0o222 or not os.access(target, os.W_OK)):
        raise ProjectWorkspaceError(f"Workspace output is read-only: {name}")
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
    with _publication(target, version["mode"], expected, temporary_name) as output:
        with os.fdopen(open_regular_input(source), "rb") as saved:
            digest = hashlib.sha256()
            while chunk := saved.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
            if digest.hexdigest() != version["sha256"]:
                raise ProjectWorkspaceError(f"Sealed workspace result changed: {target.name}")


def publish_text(target, content, *, exclusive, previous_digest=None):
    """Create a new file, or revise only our own unchanged publication."""
    previous = None if exclusive else _snapshot(target)
    if previous is not None and previous["sha256"] != previous_digest:
        raise ProjectWorkspaceError(
            f"交付路径已有其他文件或已被修改，已保留原件。请为登记记录指定独立路径（{target.name}）。"
        )
    payload = content.encode("utf-8")
    with _publication(target, previous["mode"] if previous else 0o600, previous) as output:
        output.write(payload)
    return hashlib.sha256(payload).hexdigest()


@contextlib.contextmanager
def _publication(target, mode, expected, temporary_name=None):
    with _parent_handle(target.parent) as parent:
        folder = target.parent if parent is None else Path()
        temporary = folder / (temporary_name or (".publish-" + uuid4().hex))
        name = folder / target.name
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                     0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as output:
                yield output
                output.flush()
                if hasattr(os, "fchmod"):
                    os.fchmod(output.fileno(), mode)
                os.fsync(output.fileno())
            if parent is None:
                temporary.chmod(mode)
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


def _recover(state, root, control):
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
        # A crash after commit must not turn this run's successful delivery
        # into a retained, apparently unsubmitted result on reopen.
        batch = record.get("batch", "")
        if batch.startswith("candidates-") and Path(batch).name == batch:
            if record["owner"] == _owner(state):
                shutil.rmtree(Path(state.root) / batch, ignore_errors=True)
            else:
                # A different run may finish the journal first. It never has
                # authority to remove a directory from the original run.
                _store(control / "completed" / record["owner"] / batch,
                       {"transaction": record["transaction"]})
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


def _remember_candidates(state, manifest):
    """Expose a retained batch once per run session, without replaying it."""
    path = str(manifest)
    known = state.hook_state.setdefault("_workspace_candidate_manifests", [])
    if path not in known:
        known.append(path)
        append = getattr(state, "append_transcript", None)
        if callable(append):
            with contextlib.suppress(OSError):
                append("workspace_candidates_retained", candidate_manifest=path)


def recover(state):
    """Recover a journal, delivery receipts and any private, unpublished batches."""
    project = getattr(state, "project_worktree", None)
    if project is None or state.node_type not in {"orchestrator", "_orchestrator"}:
        return
    root = Path(project).resolve()
    if (locks_for(root) / "workspace-files").is_dir():
        with _journal(root) as control:
            _recover(state, root, control)
            for completed in (control / "completed" / _owner(state)).glob("candidates-*"):
                batch = Path(state.root).resolve() / completed.name
                if not batch.is_symlink() and batch.is_dir():
                    shutil.rmtree(batch)
                completed.unlink()
            receipts = _read(control / "receipts" / _owner(state))
            if receipts:
                current = state.hook_state.setdefault("_project_root_deliveries", {})
                for name, digest in receipts.items():
                    if name not in current or (ordinary_workspace_file(root, root / name) and
                            (_snapshot(root / name) or {}).get("sha256") == digest):
                        current[name] = digest
    # A worker can stop after sealing outputs but before creating a journal.
    # Look only at this run's candidate directories, never the project tree.
    for folder in Path(state.root).resolve().glob("candidates-*"):
        manifest = folder / _CANDIDATE_MANIFEST
        if not folder.is_symlink() and not manifest.is_symlink() and manifest.is_file():
            _remember_candidates(state, manifest)


def _save_candidate(stage, candidates, name):
    """Seal one ordinary output outside the command's writable scratch directory."""
    staged = stage / name
    if (not ordinary_workspace_file(stage, staged, source=True)
            or not staged.is_file() or staged.stat().st_nlink != 1):
        return None
    saved = candidates / name
    saved.parent.mkdir(parents=True, exist_ok=True)
    try:
        return _snapshot(staged, saved)
    except (ProjectWorkspaceError, OSError):
        saved.unlink(missing_ok=True)
        raise


def _changed_paths(root, baseline, *, interruptible=False):
    return [
        name for name, version in baseline.items()
        if not ordinary_workspace_file(root, root / name, source=True)
        or _snapshot(root / name, interruptible=interruptible) != version
    ]


def _require_versions(root, versions):
    changed = _changed_paths(root, versions, interruptible=True)
    if changed:
        raise ProjectWorkspaceError(f"Workspace version conflict: {', '.join(changed)}")


def _publish(state, root, baseline, rows, candidates):
    """Publish the checked bytes, even if the command's working directory later changes."""
    with _journal(root) as control:
        _require_publication(state)
        _recover(state, root, control)
        _require_versions(root, baseline)
        if not rows:
            return []
        missing_dirs = set()
        for row in rows:
            parent = _output(state, root, row["name"]).parent
            while parent != root and not parent.exists():
                missing_dirs.add(parent.relative_to(root).as_posix())
                parent = parent.parent
        archive = control / uuid4().hex
        archive.mkdir()
        marker = control / "current.json"
        record = {"transaction": archive.name, "owner": _owner(state), "phase": "pending",
                  "batch": candidates.name,
                  "files": rows, "applying": 0, "new_parents": sorted(missing_dirs, key=lambda n: -len(Path(n).parts))}
        try:
            for i, row in enumerate(rows):
                if row["before"] is not None and _snapshot(
                    root / row["name"], archive / str(i), interruptible=True
                ) != row["before"]:
                    raise ProjectWorkspaceError(f"Workspace version conflict: {row['name']}")
            _store(marker, record)
            for i, row in enumerate(rows, 1):
                _checkpoint("workspace.publish")
                name = row["name"]
                target = _output(state, root, name)
                record["applying"] = i
                _store(marker, record)
                if row["before"] != row["after"]:
                    try:
                        _replace(target, candidates / name, row["after"], row["before"], row["temporary"])
                    except (ProjectWorkspaceError, FileExistsError):
                        # A failed version check or exclusive create precedes our rename.
                        # Even identical bytes there belong to the competing writer.
                        _store(marker, {**record, "applying": i - 1})
                        raise
            # A project editor need not respect our journal lock. Recheck the
            # inputs and installed results while rollback is still possible.
            _require_versions(root, baseline | {row["name"]: row["after"] for row in rows})
            _checkpoint("workspace.publish")
            _store(marker, {**record, "phase": "committed"})
        finally:
            _recover(state, root, control)
            if not marker.exists():
                shutil.rmtree(archive, ignore_errors=True)
        delivered = {row["name"]: row["after"]["sha256"] for row in rows}
        state.hook_state.setdefault("_project_root_deliveries", {}).update(delivered)
        return list(delivered)


async def execute(state, request, command):
    """Edit existing copies by default. Fresh computations never inherit old outputs."""
    if (state.node_type not in {"_orchestrator", "orchestrator"}
            or not state.hook_state.get("_deliverable_writes") or state.project_worktree is None):
        raise ProjectWorkspaceError("Workspace file execution requires a bound coordinator delivery grant")
    if not isinstance(request, dict) or set(request) - {"inputs", "outputs", "mode", "from_revision"}:
        raise ProjectWorkspaceError("workspace accepts inputs, outputs, mode and from_revision")
    mode = request.get("mode", "edit")
    if mode not in ("edit", "create", "regenerate"):
        raise ProjectWorkspaceError("workspace.mode must be edit, create or regenerate")
    root = Path(state.project_worktree).resolve()
    inputs = _paths(request.get("inputs", []))
    outputs = _paths(request.get("outputs", []))
    if outputs:
        _require_publication(state)
    if mode != "edit" and set(inputs).intersection(outputs):
        raise ProjectWorkspaceError(f"workspace.{mode} cannot take an output as an input")
    names = list(dict.fromkeys(inputs + outputs))
    if len({unicodedata.normalize("NFC", name).casefold() for name in names}) != len(names):
        raise ProjectWorkspaceError("Duplicate workspace file aliases")
    await _file_io(recover, state)
    past = _past_inputs(root, request, inputs, mode)
    pool = _byte_pool(root) if past or outputs else None
    run_root = Path(state.root).resolve()
    scratch = run_scratch_directory(state)
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="work-", dir=scratch) as tmp:
        stage = Path(tmp).resolve() / "files"
        stage.mkdir()
        baseline = {}
        seen_inputs = {}
        readonly = []
        for name in names:
            target = root / name
            if name in outputs:
                _output(state, root, name)
            if not ordinary_workspace_file(root, target, source=True):
                raise ProjectWorkspaceError(f"Unavailable project input: {name}")
            staged = stage / name
            staged.parent.mkdir(parents=True, exist_ok=True)
            if name in past:
                version = past[name]
                saved = _object(pool, version["sha256"])
                observed = await _file_io(_snapshot, saved, staged, interruptible=True)
                if not observed or observed["sha256"] != version["sha256"]:
                    raise ProjectWorkspaceError(f"Archived workspace version missing or corrupt: {name}")
                staged.chmod(version["mode"] & 0o555)
                readonly.append(staged)
                seen_inputs[name] = version
                continue
            if mode == "create" and name in outputs:
                if target.exists():
                    raise ProjectWorkspaceError(f"Workspace output already exists: {name}")
                baseline[name] = None
                continue
            copy = mode == "edit" or name in inputs
            version = await _file_io(_snapshot, target, staged if copy else None, interruptible=True)
            baseline[name] = version
            if name in inputs and version is None:
                raise ProjectWorkspaceError(f"Missing project input: {name}")
            if version is not None and outputs:
                await _file_io(_pin, pool, staged if copy else target, version)
            if version is not None and copy:
                seen_inputs[name] = version
                staged.chmod(version["mode"] if name in outputs else version["mode"] & 0o555)
                if name not in outputs:
                    readonly.append(staged)
        result = await command(stage, readonly)
        if result.get("status") != "success" or not outputs:
            return {**result, "published": [], "unchanged": [], "mode": mode,
                    "publication_status": "not_started" if outputs else "not_requested"}

        if run_root.resolve() != run_root or stage.resolve() != stage:
            raise ProjectWorkspaceError("Workspace run directory was redirected")
        candidates = run_root / ("candidates-" + uuid4().hex)
        mkdir_private(candidates, exist_ok=False)
        manifest = candidates / _CANDIDATE_MANIFEST
        rows = []
        unchanged = []
        invalid = []
        capture_error = None
        revision = None
        try:
            for name in outputs:
                try:
                    version = _save_candidate(stage, candidates, name)
                except (ProjectWorkspaceError, OSError) as exc:
                    # An unreadable file must not discard other valid results.
                    capture_error = capture_error or exc
                    continue
                if version is None:
                    invalid.append(name)
                elif mode == "edit" and version == baseline[name]:
                    (candidates / name).unlink()
                    unchanged.append(name)
                else:
                    rows.append({"name": name, "before": baseline[name], "after": version,
                                 "temporary": ".publish-" + uuid4().hex})
            if rows:
                # Save identity before publication can be interrupted. This is
                # a retrieval receipt, never authority to retry a replacement.
                _store(manifest, {
                    "mode": mode,
                    "inputs": seen_inputs,
                    "outputs": {row["name"]: {"before": row["before"], "after": row["after"],
                                              "path": str(candidates / row["name"])} for row in rows},
                })
            if capture_error:
                raise capture_error
            if invalid:
                raise ProjectWorkspaceError(f"Command did not produce a regular output: {', '.join(invalid)}")
            await _file_io(_verify_staged_inputs, stage, readonly, seen_inputs)
            if rows:
                for row in rows:
                    await _file_io(_pin, pool, candidates / row["name"], row["after"])
                revision = _save_revision(root, {
                    "inputs": seen_inputs,
                    "previous": {name: baseline[name] for name in outputs if baseline[name]},
                    "outputs": {row["name"]: row["after"] for row in rows},
                })
                _store(manifest, {**_read(manifest), "workspace_revision": revision})
            published = await _file_io(_publish, state, root, baseline, rows, candidates)
        except (ProjectWorkspaceError, OSError, cancellation.RunCancelled, asyncio.CancelledError) as exc:
            if not rows:
                shutil.rmtree(candidates, ignore_errors=True)
            elif manifest.is_file():
                _remember_candidates(state, manifest)
            if isinstance(exc, (cancellation.RunCancelled, asyncio.CancelledError)):
                raise
            changed = []
            with contextlib.suppress(ProjectWorkspaceError, OSError):
                changed = await _file_io(_changed_paths, root, baseline)
            exc.workspace_receipt = {
                "mode": mode, "unchanged": unchanged,
                "publication_status": "conflict" if changed else "failed",
                "changed_inputs": [name for name in changed if name in inputs],
                "changed_outputs": [name for name in changed if name in outputs],
                "candidates": {row["name"]: str(candidates / row["name"]) for row in rows},
            }
            if manifest.is_file():
                exc.workspace_receipt["candidate_manifest"] = str(manifest)
            if revision:
                exc.workspace_receipt["workspace_revision"] = revision
            raise
        if published:
            with contextlib.suppress(OSError):
                state.append_transcript(
                    "workspace_published", mode=mode, workspace_revision=revision,
                    source_revision=request.get("from_revision"),
                    inputs={name: version["sha256"] for name, version in seen_inputs.items()},
                    outputs={row["name"]: row["after"]["sha256"] for row in rows},
                )
        shutil.rmtree(candidates, ignore_errors=True)
        return {**result, "mode": mode, "published": published, "unchanged": unchanged,
                **({"workspace_revision": revision} if revision else {}),
                "publication_status": "published" if published else "unchanged"}
