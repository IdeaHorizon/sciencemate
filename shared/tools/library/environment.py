"""Read local installation metadata without importing packages or running discovered programs."""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from functools import cache, lru_cache
from itertools import islice
from pathlib import Path

from core import execution_target, materials, remote_resources, sandbox
from core.execution_context_facts import execution_options
from core.offline_resources import compute_snapshot
from core.tool_registry import ToolDefinition, register_tool

_SYSTEM_PREFIXES = (
    "/opt/homebrew",
    "/usr/local",
    "/usr",
    "/opt/conda",
    "/opt/miniconda3",
    "/opt/anaconda3",
)
_NAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.+\-]{0,95}")
_MAX_NAMES = 32
_MAX_ENTRIES = 8192


@lru_cache(maxsize=16)
def _session_directories(scope):
    # Only cache listings. Always check paths and read live resource facts afresh.
    return {}


def _eligible(path: Path, home: Path) -> bool:
    """Check each ancestor before descent, even for paths supplied by PATH or HF_HOME."""
    if not path.is_absolute() or path.drive.startswith("\\\\") or ".." in path.parts:
        return False
    if path == home or path in home.parents or path == Path(path.anchor):
        return False
    for part in (*reversed(path.parents), path):
        if part.parent == home and part.name.casefold() in {
            "desktop",
            "documents",
            "downloads",
            "movies",
            "music",
            "pictures",
            "library",
        }:
            return False
        if part.parent == Path(path.anchor) and part.name.casefold() in {"volumes", "network"}:
            return False
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            return False
    return True


def _inventory(state, packages, commands, refresh):
    home = Path.home()
    project = state.project_worktree
    scope = (state.project_id, state.session_id or state.run_id, project, home)
    listings = _session_directories(scope)
    truncated = False

    @cache
    def directory(path):
        return _eligible(path, home) and path.is_dir()

    def names(path):
        nonlocal truncated
        if not directory(path):
            return ()
        try:
            info = path.stat()
            stamp = (info.st_dev, info.st_ino, info.st_mtime_ns)
            old = listings.get(path)
            if not refresh and old and old[0] == stamp and time.monotonic() - old[1] < 60:
                entries = old[2]
            else:
                with os.scandir(path) as stream:
                    entries = tuple(e.name for e in islice(stream, _MAX_ENTRIES + 1))
                if len(listings) >= 64:
                    listings.pop(next(iter(listings)), None)
                listings[path] = (stamp, time.monotonic(), entries)
        except OSError:
            return ()
        truncated |= len(entries) > _MAX_ENTRIES
        return entries[:_MAX_ENTRIES]

    # Only query known installation layouts. Never start the candidate Python
    # interpreters (which can run .pth files and sitecustomize on startup).
    prefixes = [Path(sys.prefix)]
    if project:
        prefixes.extend((project / ".venv", project / "venv"))
    prefixes.extend(Path(os.environ[k]) for k in ("VIRTUAL_ENV", "CONDA_PREFIX") if os.getenv(k))
    system = [Path(p) for p in _SYSTEM_PREFIXES]
    prefixes.extend(system)
    conda = [home / name for name in ("miniconda3", "anaconda3", "miniforge3", ".conda")]
    prefixes.extend(conda)
    uv = Path(os.getenv("UV_PYTHON_INSTALL_DIR") or home / ".local/share/uv/python")
    for base in [uv, *(p / "envs" for p in [*conda, *system])]:
        children = sorted(names(base))
        truncated |= len(children) > 32
        prefixes.extend(base / name for name in children[:32])

    roots = [p for p in dict.fromkeys(prefixes) if directory(p)]
    environments, more_python = _interpreters(roots, packages, directory, names)
    executables, more_commands = _commands(roots, commands, names)
    caches = [home / ".cache/huggingface/hub", home / ".cache/torch", home / ".ollama/models"]
    for key, suffix in (
        ("HF_HUB_CACHE", ""),
        ("HF_HOME", "hub"),
        ("XDG_CACHE_HOME", "huggingface/hub"),
    ):
        if value := os.getenv(key):
            caches.append(Path(value) / suffix)
    return dict(
        python=environments,
        commands=executables,
        truncated=truncated or more_python or more_commands,
        model_caches=[str(p) for p in dict.fromkeys(caches) if directory(p)],
    )


def _interpreters(prefixes, packages, directory, names):
    def normalize(name):
        return re.sub("[-_.]+", "-", name).lower()

    requested = {normalize(pkg): pkg for pkg in packages}
    environments = []
    for prefix in prefixes:
        candidates = (
            [prefix / "python.exe", prefix / "Scripts/python.exe"]
            if os.name == "nt"
            else [prefix / "bin/python3", prefix / "bin/python"]
        )
        python = next((p for p in candidates if directory(p.parent) and p.is_file()), None)
        if not python:
            continue
        sites = (
            [prefix / "Lib/site-packages"]
            if os.name == "nt"
            else [
                prefix / "lib" / version / "site-packages"
                for version in names(prefix / "lib")
                if re.fullmatch(r"python3\.\d+t?", version)
            ]
        )
        for site in [p for p in sites if directory(p)] or [None]:
            if len(environments) >= 32:
                return environments, True
            # A shared prefix (e.g. Homebrew) may contain several Python versions.
            interpreter = python
            if site and os.name != "nt":
                versioned = prefix / "bin" / site.parent.name
                if versioned.is_file():
                    interpreter = versioned
            found = {}
            if site and requested:
                for entry in names(site):
                    if entry.endswith(".dist-info"):
                        dist, _, version = entry[:-10].rpartition("-")
                        if key := requested.get(normalize(dist)):
                            found[key] = version
            environments.append(
                {"python": str(interpreter), "site": str(site) if site else None, "packages": found}
            )

    return environments, False


def _commands(prefixes, commands, names):
    executables = {}
    if not commands:
        return executables, False
    bins = [p / ("Scripts" if os.name == "nt" else "bin") for p in prefixes]
    bins.extend(Path(p) for p in os.get_exec_path() if Path(p).name.lower() in {"bin", "scripts"})
    folders = list(dict.fromkeys(bins))
    for folder in folders[:64]:
        for name in names(folder):
            if not any(c.casefold() in name.casefold() for c in commands):
                continue
            if len(executables) >= 48:
                return executables, True
            candidate = folder / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                executables.setdefault(name, str(candidate))

    return executables, len(folders) > 64


def _local(state, packages, commands, refresh):
    inventory = _inventory(state, packages, commands, refresh)
    worktree = state.project_worktree
    files = materials.inventory(worktree) if worktree else []
    return dict(
        **inventory,
        **compute_snapshot(state),
        project={
            "materials": [r.path for r in files if r.present][:32],
            "mounts": {
                mode: list(map(str, roots)) for mode, roots in
                zip(("rw", "ro"), sandbox.model_tool_roots(state))
            },
        },
    )


async def inspect_environment(state, packages=None, commands=None, refresh=False, **kwargs):
    for values in (packages, commands):
        if values is not None and (
            not isinstance(values, list)
            or len(values) > _MAX_NAMES
            or any(not isinstance(v, str) or not _NAME.fullmatch(v) for v in values)
        ):
            return dict(
                status="error", error="Provide up to 32 package or command names without paths."
            )
    if kwargs or not isinstance(refresh, bool):
        return dict(status="error", error="Use packages, commands and a boolean refresh only.")
    target = execution_target.current()
    options = await asyncio.to_thread(execution_options)
    if not target.is_local:
        return dict(
            status="success",
            local_inventory="not_applicable",
            target=target.spec,
            execution_targets=options,
            guidance="Package discovery is local only. See the bound target's isolation "
            "result. Unselected targets have not been tested.",
        )
    report = await asyncio.to_thread(_local, state, packages or [], commands or [], refresh)
    report["project"]["resource_ids"] = list(await remote_resources.bound_resources(state))
    return dict(
        status="success",
        execution_targets=options,
        **report,
        guidance="Candidate paths and metadata only. Verify imports in the chosen "
        "interpreter. For missing items check declared locations next.",
    )


_NAMES = {"type": "array", "maxItems": _MAX_NAMES, "items": {"type": "string", "maxLength": 96}}
register_tool(
    ToolDefinition(
        name="inspect_environment",
        workspace_access="none",
        description="Find Python environments, distribution versions (packages), command name "
        "matches (commands), model caches, host resources, command and job budgets, "
        "the bound execution target, registered alternatives and project inputs. "
        "Use before broad searches. Example: packages=['torch'], commands=['lmp']. "
        "Use refresh=true after installation. No paths or shell commands.",
        parameters_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "packages": _NAMES,
                "commands": _NAMES,
                "refresh": {"type": "boolean"},
            },
        },
    ),
    inspect_environment,
)
