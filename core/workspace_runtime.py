"""Workspace-scoped mutation ownership and a fresh, bounded research view.

Conversation caches are views. The workspace and project job/evidence records
outlive them. Independent readers run concurrently; writers of one scientific
owner serialize across processes, without holding a lease while a job is awaited.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

_HELD: ContextVar[dict[str, object]] = ContextVar("workspace_write_leases", default={})
_VIEW_MARKER = "<current-research-state>"


def identity(state) -> dict:
    root = getattr(state, "project_worktree", None)
    if root is None:
        return {}
    path = Path(root) / ".research/workspace.json"
    if path.exists():
        data = json.loads(path.read_text())
        if data.get("version") != 1 or not data.get("workspace_id"):
            raise ValueError(f"Invalid workspace identity: {path}")
        return data
    # Direct CLI checkouts remain valid workspaces without a platform catalogue.
    return {"workspace_id": str(Path(root).resolve()), "project_id": state.project_id}


def locks_for(root: Path) -> Path:
    """Host control files live in Git metadata, outside the scientific tree."""
    from shared.lib.filesystem import io_path

    root = Path(root).resolve()
    marker = root / ".git"
    if marker.is_dir():
        common = marker
    elif not marker.exists():
        return io_path(root / ".research/locks")
    else:
        raw = marker.read_text().strip().removeprefix("gitdir: ")
        git_dir = Path(raw) if Path(raw).is_absolute() else (root / raw).resolve()
        common_file = git_dir / "commondir"
        common = (
            (git_dir / common_file.read_text().strip()).resolve()
            if common_file.is_file()
            else git_dir
        )
    return io_path(common / "research/locks" / hashlib.sha256(str(root).encode()).hexdigest())


@contextlib.asynccontextmanager
async def mutation(state):
    root = getattr(state, "project_worktree", None)
    if root is None:
        yield
        return
    from core import cancellation
    from shared.lib import filelock

    root = Path(root).resolve()
    owner = str(getattr(state, "workspace_relative_path", None) or state.node_type)
    key = str(root) + "\0" + owner
    held = _HELD.get().get(key)
    if held and held["state"] is state and held["active"]:
        yield
        return
    locks = locks_for(root)
    locks.mkdir(parents=True, exist_ok=True)
    handle = (locks / (hashlib.sha256(owner.encode()).hexdigest() + ".lock")).open("a+")
    gate = (locks / ".workspace-gate").open("a+")
    acquired = False
    token = None
    lease = {"state": state, "active": True}
    try:
        while not acquired:
            cancellation.check("workspace.write_lease")
            try:
                filelock.acquire(gate, blocking=False)
                try:
                    filelock.acquire(handle, blocking=False)
                    acquired = True
                finally:
                    filelock.release(gate)
            except OSError:
                await cancellation.run(
                    asyncio.sleep(0.05), state=state, where="workspace.write_lease"
                )
        token = _HELD.set({**_HELD.get(), key: lease})
        yield
    finally:
        if token is not None:
            lease["active"] = False
            _HELD.reset(token)
        try:
            if acquired:
                try:
                    revision = locks / "revision"
                    temporary = locks / f"revision-{uuid4().hex}.tmp"
                    temporary.write_text(uuid4().hex)
                    temporary.replace(revision)
                finally:
                    filelock.release(handle)
        finally:
            handle.close()
            gate.close()


@contextlib.contextmanager
def artifact_write_lock(state, directory=None):
    from shared.lib import filelock

    root = getattr(state, "project_worktree", None)
    if root is None:
        yield
        return
    locks = locks_for(Path(root)) / "artifacts"
    locks.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(
        str(Path(directory or (Path(root) / ".research/records.jsonl")).resolve()).encode()
    ).hexdigest()
    with (
        (locks / (key + ".lock")).open("a+") as handle,
        (locks.parent / ".workspace-gate").open("a+") as gate,
    ):
        filelock.acquire(gate)
        try:
            filelock.acquire(handle)
        finally:
            filelock.release(gate)
        try:
            yield
        finally:
            filelock.release(handle)


def artifact_transaction(function):
    """All framework/direct saves participate in the same evidence transaction."""

    @functools.wraps(function)
    def locked(state, artifact_type, name, *args, **kwargs):
        from shared.lib.artifact_policy import is_run_local

        if is_run_local(artifact_type):
            return function(state, artifact_type, name, *args, **kwargs)
        with artifact_write_lock(state):
            return function(state, artifact_type, name, *args, **kwargs)

    return locked


def refresh_context(state, messages) -> None:
    root = getattr(state, "project_worktree", None)
    if root is None:
        return
    from core import jobs
    from core.llm import framework_notice, framework_notice_body, is_framework_notice
    from core.project_workspace import _git

    root = Path(root)
    descriptor = identity(state)
    revision_path = locks_for(root) / "revision"
    revision = revision_path.read_text() if revision_path.exists() else ""
    head = _git(root, "rev-parse", "HEAD").strip()
    refs = []
    for entry in state.list_artifacts():
        if entry.get("type") not in {
            "research_state",
            "research_plan",
            "pre_registration",
            "hypothesis",
            "observation_log",
            "experiment_log",
        }:
            continue
        record = state.read_artifact(entry["id"])
        if not record:
            continue
        from core.research_state_reader import metadata_of

        refs.append(
            {
                "id": entry["id"],
                "type": entry["type"],
                "version": record.get("version", 1),
                "content_hash": record.get("content_hash"),
                "frozen": bool(metadata_of(record).get("frozen")),
                "created_at": record.get("created_at"),
                "path": str(state.find_artifact_path(entry["id"])),
            }
        )
    refs = sorted(refs, key=lambda item: str(item.get("created_at") or ""))[-24:]
    knowledge = [
        (path.name, path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted((root / ".research/knowledge").glob("*.jsonl"))
    ]
    fingerprint = hashlib.sha256(
        json.dumps([head, revision, refs, knowledge], sort_keys=True).encode()
    ).hexdigest()
    previous = state.hook_state.get("_research_view_revision")
    if previous != fingerprint:
        # Existing caches key on this generation. Changing the workspace view
        # must make an old read result ineligible for replay as current evidence.
        state.hook_state["_tool_call_cache_generation"] = (
            int(state.hook_state.get("_tool_call_cache_generation") or 0) + 1
        )
        state.hook_state["_research_view_revision"] = fingerprint
    open_jobs = [
        {
            "job_id": job.job_id,
            "run_id": job.run_id,
            "scheduler_job_id": job.scheduler_job_id,
            "recorded_status": job.status,
            "purpose": job.purpose,
        }
        for job in jobs.load(state, only_open=True)
    ]
    from core import research_state_reader

    current = research_state_reader.latest(root)
    research_state = None
    if current:
        research_state = {
            "version": current[0],
            "content": str(current[1].get("content") or "")[:12000],
            "metadata": current[1].get("metadata"),
        }
    view = {
        "project_id": state.project_id,
        "workspace": descriptor,
        "workspace_root": str(root),
        "git_head": head,
        "working_revision": revision,
        "evidence": refs,
        "research_state": research_state,
        "existing_jobs": open_jobs,
        "view_revision": fingerprint,
    }
    messages[:] = [
        message
        for message in messages
        if not (
            is_framework_notice(message) and framework_notice_body(message).startswith(_VIEW_MARKER)
        )
    ]
    messages.append(
        framework_notice(
            _VIEW_MARKER
            + "\n"
            + json.dumps(view, ensure_ascii=False)
            + "\n以上是当前项目工作区的持久化记录。先核对这些证据版本和已有作业，再继续研究。"
            "作业的登记状态需要向调度器核实；换会话不构成重新提交实验的理由。"
            "历史对话中的目录若与本视图不同，请使用当前工作区路径；保留目录用于追溯原始证据。"
            "研究中的草稿与已冻结/已验证结论应按记录区分。\n</current-research-state>"
        )
    )
