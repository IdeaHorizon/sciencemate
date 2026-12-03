"""Recompute an exported measurement group with the original inputs in their declared order."""
import argparse
import hashlib
import json
import os
import runpy
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def inside(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root) or Path(name).is_absolute():
        raise ValueError(f"Invalid archive-relative path: {name}")
    return path


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tree_members(directory):
    """Enumerate the exact regular dataset files; do not follow links into other studies."""
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError(f"Original dataset directory unavailable: {directory}")
    names = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Select data files directly for non-regular input {path}")
        if path.is_file():
            names.append(path.relative_to(directory).as_posix())
    if not names:
        raise ValueError(f"Dataset directory has no regular input files: {directory}")
    return names


def execute_staged(argv, original=None, writable=None, run_packages=None):
    """Run in the normal interpreter; check CPython project-file opens against the staged tree."""
    sys.argv = list(map(str, argv))
    sys.path.insert(0, str(Path(argv[0]).parent))
    if original:
        original = Path(original)
        writable = Path(writable)
        runtime = Path(sys.prefix).resolve()
        package_root = Path(run_packages).resolve() if run_packages else None
        sys.dont_write_bytecode = True
        def check_open(event, args):
            if event != "open" or not isinstance(args[0], (bytes, str)):
                return
            path = Path(os.fsdecode(args[0])).resolve()
            # The installed App can put this worker's runtime libraries inside
            # the project. Reading them is a runtime dependency, not a data input.
            if (package_root and path.is_relative_to(package_root)
                    and not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)):
                return
            # Runtime packages may also live in the active project virtualenv.
            if path.is_relative_to(original) and not path.is_relative_to(writable) and not path.is_relative_to(runtime):
                raise FileNotFoundError(f"Unstaged project file {path.relative_to(original)}")
        sys.addaudithook(check_open)
    runpy.run_path(sys.argv[0], run_name="__main__")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group")
    parser.add_argument("inputs", nargs="*", type=Path, help="Missing external inputs in recorded order, or the original full positional list")
    parser.add_argument("--output", type=Path, required=True, help="New path for regenerated outputs")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    package = json.loads((root / "research/manifest.json").read_text())
    builds = package.get("replay_groups", {})
    if args.group not in builds:
        parser.error("Select a recorded group: " + ", ".join(sorted(builds)))
    files = {r["project_path"]: r for r in package["files"]}
    def member(name):
        row = files[name]
        path = inside(root, row["archive_path"])
        if "sha256:" + digest(path) != row["sha256"]:
            raise ValueError(f"Exported bytes changed: {name}")
        return path
    build = json.loads(member(builds[args.group]).read_text())
    dependencies = [p for p in build.get("dependencies", []) if p not in files]
    required = [*build["inputs"], *dependencies]
    trees = build.get("input_trees", {})

    def bundled_input(name):
        keys = {(Path(name) / rel).as_posix() for rel in trees[name]} if name in trees else {name}
        if name in trees and keys != {key for key in files if key.startswith(name + "/")}:
            return False
        return bool(keys) and all(files.get(key, {}).get("sha256") == "sha256:" + build["files"][key] for key in keys)

    if len(args.inputs) == len(required):
        sources = list(args.inputs)
    else:
        missing = [name for name in required if not bundled_input(name)]
        if len(args.inputs) != len(missing):
            parser.error("Supply the missing original inputs in this order: " + ", ".join(missing)
                         + ". Alternatively supply the complete input list: " + ", ".join(required))
        provided = iter(args.inputs)
        sources = [next(provided) if name in missing else None for name in required]
    program = member(build["program"])
    if digest(program) != build["files"][build["program"]]:
        raise ValueError("Producer differs from the recorded program")
    output = args.output.resolve()
    if output.exists():
        parser.error("Select a new output path")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        work = Path(temp).resolve()
        original = []
        if "dependencies" in build:
            embedded = {build["program"], *(name for name in build["dependencies"] if name in files)}
        else:
            embedded = {name for name in files if name.endswith(".py") and name.startswith("paper/analysis/")}
        for name in sorted(embedded):
            target = inside(work, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(member(name), target)
            if name in build["files"] and digest(target) != build["files"][name]:
                raise ValueError(f"Exported dependency differs from the recorded calculation: {name}")
        for name, source in zip(required, sources):
            target = inside(work, name)
            if name in trees:
                if source is not None and tree_members(source) != trees[name]:
                    raise ValueError(f"Dataset directory members differ from the original: {name}")
                pairs = [(source / rel if source is not None else member((Path(name) / rel).as_posix()),
                          inside(target, rel)) for rel in trees[name]]
            else:
                pairs = [(source if source is not None else member(name), target)]
            for src, dest in pairs:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
                key = dest.relative_to(work).as_posix()
                if digest(dest) != build["files"][key]:
                    raise ValueError(f"Input does not match original: {key}")
            if len(original) < len(build["inputs"]):
                original.append(target)
        staged = work / "new-results"
        staged.mkdir()
        producer = inside(work, build["program"])
        subprocess.run([sys.executable, producer, *original, staged], cwd=producer.parent, check=True)
        result = staged / "results.json"
        stored = Path(builds[args.group]).with_name("results.json").as_posix()
        if not result.is_file() or json.loads(result.read_bytes()) != json.loads(member(stored).read_bytes()):
            raise ValueError("Recalculated estimates differ from the exported results")
        staged.rename(output)
    print("Recorded estimates reproduced. Recomputed files:", output)


if __name__ == "__main__":
    main()
