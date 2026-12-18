"""PROFILE.md + PROJECT.md 操作工具（curated 稳定指令层）。

个人建议留在用户私有目录，由本人在设置中确认。个人 CLI 可按明确指令处理。
项目建议保留在当前工作区，应用时重验实际指令和项目规则的版本。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from core import memory
from core.directives_loader import (
    _profile_path,
    project_anchor,
    read_profile_md,
    read_project_md,
    write_project_md,
)
from core.memory_intent import check_proposal
from core.memory_preferences import Inbox, digest, edit, read_version
from core.state import State
from core.tool_registry import ToolDefinition, register_tool
from shared.lib.filelock import exclusive


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─────────────────────────────────────────────────────────────────────────────
# read_profile —— 给 agent / user 读
# ─────────────────────────────────────────────────────────────────────────────

async def _read_profile(state: State,
                         scope: str = "both",
                         **_: Any) -> dict:
    """读 PROFILE.md (user 全局) + PROJECT.md (项目级)。

    scope: 'user' / 'project' / 'both'
    """
    out: dict[str, Any] = {"status": "success"}
    if scope in ("user", "both"):
        out["profile_md"] = read_profile_md()
    if scope in ("project", "both"):
        proot = project_anchor(state)
        out["project_md"] = read_project_md(proot) if proot else None
        out["project_root"] = str(proot) if proot else None
    return out


register_tool(
    ToolDefinition(
        name="read_profile",
        # 纯读：结果可用同样参数重调取回。重复调用紧凑化与压缩器都扫这个
        # 声明（core/tool_call_cache.cacheable_tools），不再各写一份名单。
        replayable_read=True,
        description=(
            "读用户档案（PROFILE.md，跨项目）+ 项目档案（PROJECT.md）。"
            "scope: 'user' / 'project' / 'both'（默认 both）。"
            "这两份是 curated 稳定指令层：每次 LLM call 都注入 system_prompt。"
            "比 memory directive 重，比 KB 轻 —— user 显式确认过的稳定偏好/约定。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["user", "project", "both"],
                            "default": "both"},
            },
        },
        risk_level="low",
    ),
    _read_profile,
)


# ─────────────────────────────────────────────────────────────────────────────
# propose_profile_update —— agent 提议改，等人审
# ─────────────────────────────────────────────────────────────────────────────

async def _propose_profile_update(
    state: State,
    scope: str,
    section: str,
    new_content: str,
    reasoning: str,
    operation: str = "append",
    target_node: str | None = None,
    supersedes: str | None = None,
    **_: Any,
) -> dict:
    """提议改 PROFILE.md / PROJECT.md 的某段。

    scope: 'user' (PROFILE.md) / 'project' (PROJECT.md)
    section: 例 "## 交互偏好" / "## 项目约束" / "## 节点级指令"
    new_content: 要 append 的一行 / 整段 content
    operation:
      'append' - append 到 section（默认）
      'replace_section' - 替换整个 section（小心用）
      'replace_all' - 替换整个文件（极少用，需 user 极慎重）
    target_node: 仅 PROJECT.md "## 节点级指令" 段下添加 `### <node>` 子段时用
    """
    # scope / operation 枚举、new_content / reasoning 非空由 parameters_schema
    # 声明，派发口核一次，这里不再手写。
    if scope == "project" and not project_anchor(state):
        return {"status": "error",
                "error": "scope=project 需要 state.project_root（这次 run 没传 project_id）"}

    from shared.tools.library.proposals import (
        _inbox_lock,
        _kb_proposals_path,
        _read_jsonl,
        _rewrite_jsonl,
    )
    said = state.hook_state.get("_user_utterances") or []
    if state.hook_state.get("human_intake_ref"):
        from core.research_intake import session_human_requests
        entries = session_human_requests(state)
        if not entries or entries[-1].get("source") != "user":
            return {"status": "error", "error": "missing_human_source"}
        said = [entries[-1]["text"]]
    if said:
        reason = check_proposal(said[-1], scope)
        if reason:
            return {"status": "error", "error": reason}
    proposal_id = ("personal_" if scope == "user" else "prop_") + uuid.uuid4().hex
    record = {
        "id": proposal_id,
        "at": _now(),
        "proposed_by_run_id": state.run_id,
        "origin_request": state.hook_state.get("human_intake_ref"),
        "proposed_by_node_type": state.node_type,
        "proposal_type": (
            "profile_update" if scope == "user" else "project_update"
        ),
        "target_entity": "PROFILE.md" if scope == "user" else "PROJECT.md",
        "target_id": section,
        "proposed_action": f"{operation} → {section}",
        "reasoning": reasoning,
        "extra": {
            "scope": scope,
            "section": section,
            "new_content": new_content,
            "operation": operation,
            "target_node": target_node,
        },
        "status": "pending",
    }
    try:
        if scope == "user":
            inbox = personal_inbox(state)
            proposal_id = inbox.propose(record, supersedes=supersedes)
        else:
            path = _kb_proposals_path(state)
            with exclusive(_inbox_lock(path)):
                records = _read_jsonl(path)
                content = read_version(project_anchor(state) / "PROJECT.md")
                if edit(content, record["extra"]) == content:
                    return {"status": "error", "error": "already_effective"}
                record.update(base=digest(content), law_base=memory.law_digest(memory.laws(state)))
                found = not supersedes
                for existing in records:
                    if existing.get("proposal_type") != "project_update" or existing.get("status") != "pending":
                        continue
                    if existing.get("id") == supersedes and existing.get("target_id") == section:
                        existing["status"] = "superseded"
                        found = True
                    elif (existing.get("base") != record["base"] or
                          existing.get("law_base") != record["law_base"]):
                        existing["status"] = "stale"
                    elif existing.get("extra") == record["extra"]:
                        return {"status": "success", "proposal_id": existing["id"],
                                "scope": scope, "effective": False, "duplicate": True}
                if not found:
                    return {"status": "error", "error": "stale_proposal"}
                path.parent.mkdir(parents=True, exist_ok=True)
                _rewrite_jsonl(path, [*records, record])
    except (OSError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    return {"status": "success", "proposal_id": proposal_id, "scope": scope, "effective": False,
            "note": ("个人偏好尚未生效。受管平台请本人在研究设置中确认。"
                     if scope == "user" else "待确认。通过后只影响当前项目分支。")}


def personal_inbox(state: State) -> Inbox:
    from shared.tools.library.proposals import _managed
    actor = getattr(state, "actor_id", None)
    if not actor and _managed(state):
        raise ValueError("personal_identity_required")
    return Inbox(_profile_path(), str(actor or "local"))


register_tool(
    ToolDefinition(
        name="propose_profile_update",
        description=(
            "提议改 PROFILE.md（user 全局）或 PROJECT.md（项目级）。"
            "仅待本人审核。个人草稿仅本人在研究设置中确认，确认前未生效，不要写入项目。"
            "用法：agent 在 chat 中检测到 user 说出**持久性约束**（'以后'/'始终'/"
            "'每次'/'我偏好'）→ 调这个工具记录提议。"
            "scope='user' → PROFILE.md；scope='project' → PROJECT.md。"
            "section 例：'## 交互偏好' / '## 项目约束' / '## 节点级指令'。"
            "operation 默认 'append'（append 一行到 section）。"
            "reasoning 非空 —— 说清为什么，让 user 知道。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["user", "project"]},
                "section": {"type": "string",
                              "description": "目标 markdown section header，例 '## 交互偏好'"},
                "new_content": {"type": "string", "minLength": 1},
                "reasoning": {"type": "string", "minLength": 1,
                              "description": "非空，说清为什么要改（让 user 知道）"},
                "operation": {"type": "string",
                                "enum": ["append", "replace_section", "replace_all"],
                                "default": "append"},
                "supersedes": {"type": "string", "description": "替换同范围同节待审草稿的 ID"},
                "target_node": {"type": "string",
                                  "description": "可选；PROJECT.md '## 节点级指令' 段下加 '### <node>' 子段时用"},
            },
            "required": ["scope", "section", "new_content", "reasoning"],
        },
        risk_level="low",
    ),
    _propose_profile_update,
)


# ─────────────────────────────────────────────────────────────────────────────
# 内部 helper：resolve_proposal accept 时调，真正写文件
# ─────────────────────────────────────────────────────────────────────────────

def apply_profile_update(state: State, proposal: dict) -> dict:
    """proposals.py resolve_proposal 路由到这里时调。

    返回 {wrote_path: str}。失败抛异常。
    """
    extra = proposal.get("extra") or {}
    anchor = project_anchor(state)
    if proposal.get("proposal_type") != "project_update" or extra.get("scope") != "project" or not anchor:
        raise ValueError("project_review_required")
    current = read_version(anchor / "PROJECT.md")
    if (proposal.get("base") != digest(current)
            or proposal.get("law_base") != memory.law_digest(memory.laws(state))):
        raise ValueError("stale_project_instructions")
    written = write_project_md(anchor, edit(current, extra))
    return {"wrote_path": str(written)}
