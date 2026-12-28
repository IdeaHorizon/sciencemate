"""Carry explicitly selected workspace versions to a new directory, without the project cache."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat

from core.project_workspace import ProjectWorkspaceError, ordinary_workspace_file
from core import workspace_files as files
from shared.lib.filesystem import open_regular_input
from shared.lib.private_files import mkdir_private

_ROLES = ("inputs", "previous", "outputs")


def _entry(folder, role, name):
    path = folder / role / name
    if (role not in _ROLES or not ordinary_workspace_file(folder, path, source=True)
            or path.resolve() != path):
        raise ValueError(f"Invalid snapshot entry: {name!r}")
    return path


def export(root: Path, revision: str, destination: Path, **selection) -> str:
    """Write ordinary files. A complete export has a manifest, written last."""
    root = root.resolve(strict=True)
    folder = destination.parent.resolve(strict=True) / destination.name
    if folder.is_relative_to(root) or set(selection) - set(_ROLES):
        raise ValueError("Choose a new location outside the workspace and valid file roles")
    entries = {}
    for role, names in selection.items():
        if names:
            entries[role] = files._past_inputs(
                root, {"from_revision": {"id": revision, "files": role}},
                files._paths(names), "create",
            )
    if not entries:
        raise ValueError("Select at least one file")
    pool = files._byte_pool(root)
    mkdir_private(folder, exist_ok=False)
    for role, versions in entries.items():
        for name, version in versions.items():
            target = _entry(folder, role, name)
            # Keep executable bits in the manifest only. Inspect before running.
            files._replace(target, files._object(pool, version["sha256"]),
                           {**version, "mode": 0o600}, None)
    manifest = json.dumps({"revision": revision, "files": entries}, sort_keys=True, indent=2)
    files.publish_text(folder / "manifest.json", manifest, exclusive=True)
    return hashlib.sha256(manifest.encode()).hexdigest()


def verify(folder: Path, expected: str) -> int:
    """Verify against an independently retained digest. No project, Git or object pool."""
    folder = folder.resolve(strict=True)
    manifest = folder / "manifest.json"
    with os.fdopen(open_regular_input(manifest), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Expected a regular manifest")
        data = stream.read()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Snapshot manifest failed verification")
    entries = json.loads(data)["files"]
    checked = {manifest}
    for role, versions in entries.items():
        for name in files._paths(list(versions)):
            target = _entry(folder, role, name)
            version = files._snapshot(target)
            if not version or version["sha256"] != versions[name]["sha256"]:
                raise ValueError(f"Snapshot content missing or changed: {role}/{name}")
            checked.add(target)
    for path in folder.rglob("*"):
        if path.is_symlink() or (not path.is_dir() and path not in checked):
            raise ValueError(f"Unexpected snapshot entry: {path.name}")
    return len(checked) - 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    copy = sub.add_parser("export")
    copy.add_argument("project", type=Path)
    copy.add_argument("revision")
    copy.add_argument("directory", type=Path)
    for role in _ROLES:
        copy.add_argument("--" + role, nargs="+")
    check = sub.add_parser("verify")
    check.add_argument("directory", type=Path)
    check.add_argument("sha256")
    args = parser.parse_args()
    try:
        if args.action == "export":
            print(export(args.project, args.revision, args.directory,
                         **{role: getattr(args, role) for role in _ROLES}))
        else:
            print(f"Verified {verify(args.directory, args.sha256)} files")
    except (OSError, ValueError, ProjectWorkspaceError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
