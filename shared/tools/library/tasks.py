"""v2.0：`task` dispatcher 工具 —— first-class TaskList API。

跟 KB 的 `curator_scan(scan_type=...)` / memory 的 `update_memory(action=...)`
同样 pattern：单工具 + action enum。

跨节点持久（按研究工作区分开）。task 清单是节点的私账：它不拦执行——真正的执行闸在
run_node 派发前查 `pending_post_node_flow`；这里只如实记账。

详见 `core/tasks.py`。
"""
from __future__ import annotations

from typing import Any

from core.state import State
from core.tasks import TaskList, TaskListError, task_directory
from core.tool_registry import ToolDefinition, register_tool

_TASK_ACTIONS = ("create", "contract", "start", "complete", "block", "unblock", "list", "get")
_TASK_FILTERS = ("pending", "in_progress", "completed", "blocked", "all")


def _get_task_list(state: State) -> TaskList | None:
    """从 state 找 tasks dir；无 project_root 返 None（不能用 task 系统）。"""
    if not state.project_root:
        return None
    return TaskList(task_directory(state))


async def _task(
    state: State,
    action: str,
    task_id: str | None = None,
    title: str = "",
    description: str = "",
    parent_id: str | None = None,
    blocked_reason: str = "",
    notes: str = "",
    filter: str | None = None,
    objective: str = "",
    intended_use: str = "",
    target_node: str = "",
    prereg_artifact_id: str = "",
    prereg_version: str = "",
    prereg_content_hash: str = "",
    no_prereg_reason: str = "",
    parent_revision_digest: str = "",
    reason: str = "",
    proposal_reference: dict | None = None,
    planned_task_key: str = "",
    **_: Any,
) -> dict:
    """任务管理统一入口。`action` 决定操作。

    Args:
      action ∈ {create | start | complete | block | unblock | list | get}
      task_id: 操作目标（除 create / list 外都需要）
      title, description: create 用
      parent_id: create 时可选，挂在哪个父 task 下
      blocked_reason: block 时必填
      notes: complete 时可选备注
      filter: list 时过滤 ∈ {pending | in_progress | completed | blocked | all}

    action / filter 枚举由 parameters_schema 声明、派发口核一次。条件必填
    （create / list 之外都要 task_id）schema 表达不了，只在这里查一次；空 title
    与空 blocked_reason 交 core/tasks（前者如实记「(未命名)」，后者 TaskListError
    经下方转述）。
    """
    tl = _get_task_list(state)
    if tl is None:
        return {
            "status": "error",
            "error": "task 系统需要 project_id（项目级持久）。"
                       "起 run 时传 --project-id 或 chat.py --project 即可。",
        }
    if action not in ("create", "list") and not task_id:
        return {"status": "error", "error": f"{action} 需要 task_id"}

    if (proposal_reference is not None or planned_task_key) and action != "contract":
        return {"status": "error", "error": "proposal_reference/planned_task_key only apply to action=contract"}

    try:
        if action == "create":
            t = tl.create(
                title=title, description=description,
                owner_node=state.node_type, run_id=state.run_id,
                parent_id=parent_id,
                session_id=str(getattr(state, "session_id", "") or ""),
            )
            return {
                "status": "success", "task": t.to_dict(),
                "task_instance_uuid": t.task_instance_uuid,
                "hint": (
                    "任务已加入可选工作清单。普通节点委派直接给 node_type 和 task 即可，"
                    "不要求合同或预注册。需要引用已有合同身份时使用其精确 uuid/digest。"),
            }

        if action == "contract":
            # ── 写一条合同 revision（#1080 第 2 条 / #1097 第 1 条）──────────
            #
            # 它和 status 是**两本账**：status 说"做到哪了"（可改写），合同说
            # "被安排去做什么"（不可改写）。这里只写合同，一个字都不碰 status。
            from core.task_contract import (
                PreregAssignment, PreregAssignmentUnresolved, TaskContractError,
                TaskContractLog, resolve_exact_prereg,
            )

            t = tl.get(task_id) if task_id else None
            if t is None:
                return {"status": "error",
                        "error": f"找不到任务 {task_id!r}（可以传 Txx 或 task_instance_uuid）"}
            uuid = t.task_instance_uuid
            if not uuid:
                return {
                    "status": "error",
                    "error": (
                        f"任务 {t.id} 是旧记录，没有 task_instance_uuid —— 合同必须挂在"
                        "一个不可变身份上。请新建一个任务再写合同。"),
                }
            if prereg_artifact_id and no_prereg_reason:
                return {
                    "status": "error",
                    "error": ("prereg_artifact_id 与 no_prereg_reason 互斥：要么绑一份"
                              "确切的预注册，要么明说这一趟不绑并给理由。两个都填等于"
                              "没做决定。"),
                }
            assignment = None
            selected = None
            filled_from = ""
            try:
                from core.planned_task_proposal import ProposalPending, select_for_contract
                from core.naming import same_node
                if proposal_reference is not None or planned_task_key:
                    if proposal_reference is None:
                        raise ProposalPending("planned_task_selection_required", "Select an exact proposal reference")
                    selected = select_for_contract(state, proposal_reference, planned_task_key)
                    if (no_prereg_reason or prereg_artifact_id or prereg_version or prereg_content_hash
                            or (objective and objective != selected.task.objective)
                            or (intended_use and intended_use != selected.task.intended_use)
                            or (target_node and not same_node(target_node, selected.task.recommended_node))):
                        raise ProposalPending("planned_task_selection_conflict",
                            "Selected proposal and explicit contract fields disagree; choose one exact source")
                    objective = selected.task.objective
                    intended_use = selected.task.intended_use
                    target_node = selected.task.recommended_node
                    assignment = PreregAssignment.exact(selected.prereg.artifact_id,
                        version=selected.prereg.version, content_hash=selected.prereg.content_hash)
                elif intended_use == "confirmatory":
                    from core.formal_study import REDISPATCH
                    raise ProposalPending("test_declaration_missing", REDISPATCH)
                elif prereg_artifact_id:
                    # exact 绑定三件齐全才写得进合同（#1099）：只给 id 时从冻结 head
                    # 补 version + content_hash，补不齐 / 对不上账就在这一步拒 ——
                    # 不留给子 run 起步时以 prereg_assignment_invalid 才暴露。
                    assignment, filled_from = resolve_exact_prereg(
                        state, prereg_artifact_id, version=prereg_version,
                        content_hash=prereg_content_hash)
                elif no_prereg_reason:
                    assignment = PreregAssignment.none(no_prereg_reason)
                rev = TaskContractLog(tl.tasks_dir).append(
                    task_instance_uuid=uuid,
                    objective=objective or t.title,
                    intended_use=intended_use,
                    target_node=target_node or t.owner_node,
                    prereg_assignment=assignment,
                    actor=f"{state.node_type}:{state.run_id}",
                    reason=reason,
                    parent_revision_digest=parent_revision_digest,
                    planned_task=selected.as_dict() if selected is not None else None,
                )
            except ProposalPending as exc:
                return exc.as_dict()
            except PreregAssignmentUnresolved as exc:
                return {"status": "error", "error_code": "prereg_assignment_unresolved",
                        "error": str(exc), **exc.detail}
            except TaskContractError as exc:
                return {"status": "error", "error": str(exc)}
            return {
                "status": "success",
                "task_instance_uuid": uuid,
                "task_contract_revision": rev.revision,
                "task_contract_digest": rev.digest,
                "target_node": rev.target_node,
                **({"planned_task": rev.planned_task} if rev.planned_task is not None else {}),
                "prereg_assignment": rev.assignment_kind,
                **({"prereg_binding": {**assignment.as_dict(), "filled_from": filled_from}}
                   if filled_from else {}),
                "hint": (
                    "派发时带上 task_instance_uuid + task_contract_digest。"
                    + ("⚠️ 这份合同**没有**安排预注册绑定（pending_assignment）："
                       "要么 prereg_artifact_id 绑一份，要么 no_prereg_reason 明说不绑。"
                       if rev.assignment_kind == "pending_assignment" else "")),
            }

        if action == "start":
            t = tl.start(task_id, owner_node=state.node_type,
                         session_id=str(getattr(state, "session_id", "") or ""))
            return {"status": "success", "task": t.to_dict()}

        if action == "complete":
            # task 清单是私账，标 complete 不改变任何执行事实；人工决定
            # （retry/revise/redirect）真正的执行闸在 run_node 派发前查
            # pending_post_node_flow，不在这里立第二份判决。
            t = tl.complete(task_id, notes=notes or None)
            return {"status": "success", "task": t.to_dict()}

        if action == "block":
            t = tl.block(task_id, reason=blocked_reason)
            return {"status": "success", "task": t.to_dict()}

        if action == "unblock":
            t = tl.unblock(task_id)
            return {"status": "success", "task": t.to_dict()}

        if action == "list":
            from core.paths import research_scope

            f = filter or "all"
            tasks = tl.list_all() if f == "all" else tl.filter(status=f)
            return {
                "status": "success",
                "count": len(tasks),
                **({
                    "scope": "current_workspace",
                    "scope_note": (
                        "下列任务都属于当前研究，包含此研究其他会话的待办。核对研究清单时要计入它们。"
                        "查询清单不会授权接手任务。"
                    ),
                } if research_scope(state) else {}),
                "tasks": [t.to_dict() for t in tasks],
            }

        # action == "get"
        t = tl.get(task_id)
        if t is None:
            return {"status": "error", "error": f"task_id={task_id!r} 不存在"}
        return {"status": "success", "task": t.to_dict()}

    except TaskListError as e:
        return {"status": "error", "error": str(e)}
    except Exception as e:
        return {"status": "error",
                "error": f"{type(e).__name__}: {str(e)[:200]}"}


register_tool(
    ToolDefinition(
        name="task",
        description=(
            "**长任务清单管理（first-class TaskList）**。`action` 决定操作：\n\n"
            "  - `create`：新建 task（status=pending）。title 空则记「(未命名)」，可选 description / parent_id（挂在哪个父 task 下）。"
            "返回里的 **task_instance_uuid 才是身份**，Txx 只是给人读的别名\n"
            "  - `contract`：给这个 task 写一条**不可改写**的合同 revision —— 这一趟要做什么"
            "（objective / intended_use / target_node），以及**绑哪份预注册**：\n"
            "      · `prereg_artifact_id`(+`prereg_version`/`prereg_content_hash`) = 确切绑这一份。"
            "只给 id 时从它的**冻结 head** 补齐版本与哈希（返回的 `prereg_binding` 写明绑了哪一版）；"
            "head 未冻结、或草稿压在旧冻结版上，会被拒并列出冻结版让你点名 `prereg_version`；\n"
            "      · `no_prereg_reason` = 明说这一趟不绑（这是一个决定，所以要理由）；\n"
            "      · 两个都不给 = **pending_assignment（还没安排）**，不等于「明确不绑」。\n"
            "    改主意就带 `parent_revision_digest` 再写一条，旧的留着 —— 这本账只追加。\n"
            "    采纳验证性检验用 proposal_reference 和 planned_task_key，平台核对版本与用途。显式引用合同用 "
            "`task_instance_uuid` + `task_contract_digest`；普通委派直接用 node_type/task。\n"
            "  - `start`：开始做某 task（同一 owner 可并行多个 in_progress）。\n"
            "  - `complete`：标记完成。可选 notes 写完成笔记\n"
            "  - `block`：标 blocked。必填 blocked_reason（非空，说清为什么被卡）\n"
            "  - `unblock`：blocked → pending（恢复可 start）\n"
            "  - `list`：列本项研究的任务，跨会话共享。按研究查询时计入所有会话的匹配项（可 filter ∈ pending/in_progress/completed/blocked/all）\n"
            "  - `get`：按 task_id 看单个详情\n\n"
            "**何时用 task vs scratchpad vs memory**：\n"
            "  - **task**: 结构化 plan，跨 run 持久，每轮 LLM 看到，状态机驱动\n"
            "  - **scratchpad**: 单 run 内自由速记下一步思路（write_scratchpad）\n"
            "  - **memory**: 跨 run soft recall（pitfalls / workflows / preferences）"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_TASK_ACTIONS),
                },
                "task_id": {"type": "string",
                             "description": "create / list 外都需要"},
                "title": {"type": "string", "description": "create 用；空则记「(未命名)」"},
                "description": {"type": "string",
                                  "description": "create 可选"},
                "parent_id": {"type": "string",
                                "description": "create 可选，挂在哪个父 task 下"},
                "blocked_reason": {"type": "string",
                                    "description": "block 必填：非空，说清为什么被卡"},
                "notes": {"type": "string",
                            "description": "complete 可选"},
                "filter": {"type": "string",
                            "enum": list(_TASK_FILTERS),
                            "description": "list 可选"},
                "objective": {"type": "string",
                                "description": "contract：这一趟要达成什么（不填则用 task 标题）"},
                "intended_use": {"type": "string",
                                   "description": "contract：产出打算怎么用（如 confirmatory / 构建 / 诊断）"},
                "target_node": {"type": "string",
                                  "description": "contract：安排给哪个节点"},
                "prereg_artifact_id": {"type": "string",
                                         "description": "contract：确切绑这一份预注册。与 no_prereg_reason 互斥"},
                "prereg_version": {"type": "string",
                                     "description": "contract 可选：省略则从冻结 head 补；给了就必须是冻结版"},
                "prereg_content_hash": {"type": "string",
                                          "description": "contract 可选：省略则按所选版本从账本补；给了就必须对得上"},
                "proposal_reference": {"type": "object", "additionalProperties": False,
                    "properties": {"artifact_id": {"type": "string"}, "version": {"type": "string"},
                                   "content_hash": {"type": "string"}},
                    "required": ["artifact_id", "version", "content_hash"],
                    "description": "contract：显式选择冻结 planned_task_proposal 的确切版本与 hash"},
                "planned_task_key": {"type": "string",
                    "description": "contract：该 proposal 内的 stable planned-task key，不从 next_steps 猜"},
                "no_prereg_reason": {"type": "string",
                                       "description": "contract：明说这一趟不绑预注册，并给理由。与 prereg_artifact_id 互斥"},
                "parent_revision_digest": {"type": "string",
                                             "description": "contract：改主意时指明接在哪条之后"},
                "reason": {"type": "string", "description": "contract：为什么写这一版"},
            },
            "required": ["action"],
        },
        risk_level="low",
    ),
    _task,
)
