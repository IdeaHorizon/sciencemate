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
RESEARCH_VIEW_SLOT = "current_research_state"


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
    from core.ledger import iter_heads
    from core.llm import framework_notice, framework_notice_body, is_framework_notice
    from core.project_workspace import _git
    from shared.lib.artifact_policy import research_evidence_role

    root = Path(root)
    descriptor = identity(state)
    revision_path = locks_for(root) / "revision"
    revision = revision_path.read_text() if revision_path.exists() else ""
    head = _git(root, "rev-parse", "HEAD").strip()
    # The ledger already contains versions and hashes, even for large tables.
    # Reading an index must neither read those bodies nor certify their content.
    entries = [a for a in iter_heads(root) if research_evidence_role(a.artifact_type)
               or a.artifact_type in {"hypothesis", "analysis_report"}]
    refs = []
    for entry in entries[-24:]:
        path = root / entry.path
        if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            continue
        refs.append(
            {
                "id": entry.artifact_id,
                "type": entry.artifact_type,
                "version": entry.version,
                "content_hash": entry.sha256,
                "frozen": entry.frozen,
                "produced_by_run_id": entry.produced_by_run_id,
                "created_at": entry.created_at,
                "path": str(path),
            }
        )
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

    current = research_state_reader.latest(root, state=state)
    research_state = None
    if current:
        research_state = research_state_reader.workspace_state_view(*current, state=state)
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
    notice = framework_notice(
        _VIEW_MARKER
        + "\n"
        + json.dumps(view, ensure_ascii=False)
        + "\n以上是当前项目工作区的持久化记录。先核对这些证据版本和已有作业，再继续研究。"
        "作业的登记状态需要向调度器核实；换会话不构成重新提交实验的理由。"
        "历史对话中的目录若与本视图不同，请使用当前工作区路径；保留目录用于追溯原始证据。"
        "索引只列最近 24 项相关登记。登记、冻结不代表结论已验证。\n</current-research-state>"
    )
    notice.context_slot = RESEARCH_VIEW_SLOT
    messages.append(notice)
