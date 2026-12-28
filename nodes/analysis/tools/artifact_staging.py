"""Stage large Analysis artifact bodies on disk — avoid re-sending in LLM output."""
from __future__ import annotations

from pathlib import Path

from core import paths
from core.kb_history import atomic_write
from core.ledger import sha256_text
from core.project_workspace import mutable_node_path, resolve_tool_path, tool_relpath
from core.secrets import is_sensitive_path
from core.state import State

_ARTIFACT_DRAFT_FILES = {
    "research_plan": "research_plan.md",
    "seed_research_plan": "seed_research_plan.md",
    "analysis_research_overview": "analysis_research_overview.md",
    "hypothesis_innovation_report": "hypothesis_innovation_report.md",
    "analysis_output_validation": "analysis_output_validation.md",
}


def draft_filename(artifact_type: str) -> str:
    """草稿的**文件名**。目录由 `paths.analysis_drafts_dir` 唯一决定。

    这里以前返回的是一整条相对路径（`outputs/hypothesis/drafts/x.md`），那是
    第三个锚点：文件实际写在 `<worktree>/hypothesis/drafts/`，返回的字符串却
    两个真锚点都对不上，于是它自己那句"下一步 save_artifact(content_from_file=…)"
    在平台上 100% 读不到。目录的真相源只能有一个，这里只管文件名。
    """
    return _ARTIFACT_DRAFT_FILES.get(artifact_type, f"{artifact_type}.md")


def draft_path(state: State, artifact_type: str) -> Path:
    """草稿的绝对落点 —— 写方和读方都问这里，不各自拼。"""
    name = draft_filename(artifact_type)
    if Path(name).name != name or "\\" in name:
        raise ValueError("Draft type must name a single file")
    return mutable_node_path(state, paths.analysis_drafts_dir(state) / name)


def read_selected_draft(state: State, selected_path: str) -> str:
    path = resolve_tool_path(state, selected_path, write=False)
    if reason := is_sensitive_path(path):
        raise ValueError(reason)
    if not path.is_file():
        raise ValueError(f"Draft file is unavailable: {selected_path}")
    return path.read_bytes().decode("utf-8")


def stage_draft(state: State, artifact_type: str, content: str) -> dict:
    """Keep the editable draft. A plan receipt points at the exact submitted bytes."""
    path = draft_path(state, artifact_type)
    data = content.encode("utf-8")
    digest = sha256_text(content)
    source = path
    if artifact_type == "research_plan":
        # A subsequent staging call (including another Analysis caller) may
        # replace the editable working copy before its owner audits or submits.
        source = mutable_node_path(
            state, paths.analysis_drafts_dir(state) / "by-content" / digest / path.name)
        if not source.is_file() or source.read_bytes() != data:
            atomic_write(source, data)
    changed = not path.is_file() or path.read_bytes() != data
    if changed:
        atomic_write(path, data)
    state.files_read.update((str(source.resolve()), str(path.resolve())))
    result = {
        "staged_file": tool_relpath(state, source),
        "working_file": tool_relpath(state, path),
        "bytes": len(data),
        "sha256": digest,
        "draft_status": "staged" if changed else "reused",
    }
    if artifact_type == "research_plan" and changed:
        state.append_transcript("plan_draft_saved", **result)
    return result


def stage_draft_content(state: State, artifact_type: str, content: str) -> str:
    return stage_draft(state, artifact_type, content)["staged_file"]
