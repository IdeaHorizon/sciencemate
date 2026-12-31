"""run_node / run_nodes_parallel 工具：让 LLM 把任意子节点当作 subagent 调起来。

核心契约：
  - 调起一个子节点 = 起一个独立 agent loop（独立 messages、独立 max_turns）。
  - 父子节点共享 project（同一 project_id → memory + KB 跨节点持久化）。
  - artifact 是显式契约：父在调用时显式传 forward_artifact_ids，子完成后自动
    把 required_output_artifact_types 的产出回填到父的 artifacts/。
  - 安全约束：
      * 父 harness 必须在 callable_nodes 里声明允许调哪些子节点。
      * 递归深度 ≤ MAX_DEPTH（默认 4），防止 LLM 失控自递归。
      * 并行最多 MAX_PARALLEL 个（默认 5），避免一次起几十个把 LLM 配额烧光。

用法（LLM 视角）：
  run_node(node_type="literature", node_inputs={"research_question": "..."},
            forward_artifact_ids=["pre_registration__h1"])
  → 返回 child summary（status、artifacts、final_text_preview 等）。

  run_nodes_parallel(jobs=[
    {"node_type": "literature", "node_inputs": {"research_question": "A"}},
    {"node_type": "literature", "node_inputs": {"research_question": "B"}},
  ])
  → 并行起多个 child，返回 list of summary。一个失败不影响其它。

也可以读取子 run 的非 required_output 产出：
  read_external_artifact(run_id="<child run id>", artifact_id="...")
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from typing import Any

from core import research_isolation, run_history
from core.conversation_store import UnconfirmedToolOutcome
from core.harness import NodeHarness
from core.naming import (
    canonical_artifact_type,
    canonical_node_fields,
    canonical_node_type,
    same_node,
)
from core.paths import research_scope, run_in_scope
from core.state import State
from core.tool_registry import HandoffView, ToolDefinition, register_tool

log = logging.getLogger("run_node_tool")

MAX_DEPTH = int(os.getenv("HARNESS_FRAMEWORK_MAX_SUBAGENT_DEPTH", "4"))
MAX_PARALLEL = int(os.getenv("HARNESS_FRAMEWORK_MAX_PARALLEL", "5"))


# Only an already-issued legacy decision may resume its accepted action.
# Ordinary dispatch never acquires a review/decision obligation.
_LEGACY_DECISION = ContextVar("legacy_decision_action", default=None)


@contextmanager
def legacy_decision_action(entry):
    token = _LEGACY_DECISION.set(entry)
    try:
        yield
    finally:
        _LEGACY_DECISION.reset(token)


# ── #143 gap 3：run 与 task 生命周期机械绑定 ─────────────────────────────────
# 根因：run_node 不持有 task_id，child incomplete/error/cancelled 后没有任何
# 机制闭合关联 task —— 只能指望 orchestrator LLM 记得手动 update，实测没做到，
# task 永久卡 in_progress，恢复项目时无法从 ledger 判断该阶段是否还在跑。
# 修法：run_node 收可选 task_id，框架在 start / 非 completed 终态时确定性更新。
# 全部 best-effort（无 project_root / 无该 task / 状态非法都不炸，不能让 task
# 记账反噬主流程）。


def _task_start_best_effort(state: State, task_id: str | None, owner_node: str) -> None:
    if not task_id:
        return
    try:
        from shared.tools.library.tasks import _get_task_list

        tl = _get_task_list(state)
        if tl is None:
            return
        t = tl.get(task_id)
        if t is not None and t.status == "pending":
            tl.start(task_id, owner_node)  # 已 in_progress / 别的状态 → 不动
    except Exception as e:
        log.debug("task_start_best_effort(%s) 忽略：%s", task_id, e)


def _task_block_best_effort(state: State, task_id: str | None, reason: str) -> None:
    if not task_id:
        return
    try:
        from shared.tools.library.tasks import _get_task_list

        tl = _get_task_list(state)
        if tl is None:
            return
        t = tl.get(task_id)
        if t is not None and t.status != "completed":
            tl.block(task_id, reason)
    except Exception as e:
        log.debug("task_block_best_effort(%s) 忽略：%s", task_id, e)


# Legacy decision readers below are retained only for already-issued pauses.
# They do not create obligations for new runs.

# The target on a historical accepted action is stored at dispatch time.
_ACTION_TARGET_KEY = "action_target_node"


def _in_progress_target(entry: dict) -> str | None:
    """这个 entry 当初实际起的是哪个节点。

    `action_target_node` 是起的时候落的权威值。回退链只为**读旧 entry**存在
    （本次修复之前落盘的 flow entry 没有这个字段）：先认人工授权目标，再认
    顺延目标 —— 两者正是 `_authorized_action_target()` 当时会返回的东西。
    """
    for key in (_ACTION_TARGET_KEY, "authorized_target_node", "deferred_to_node"):
        value = str(entry.get(key) or "").strip()
        if value:
            return canonical_node_type(value)
    return None


def _prior_state(entry: dict) -> str:
    """action_in_progress 之前它是什么状态 —— 失败/重启时退回这里。"""
    prior = str(entry.get("action_prior_state") or "").strip()
    if prior:
        return prior
    # 旧 entry 没记：顺延来的看得出来（deferred_to_node 只有顺延路径会写）。
    if entry.get("deferred_to_node"):
        return "deferred_to_analysis"
    return "action_authorized"


def _reset_authorized_action(
    state: State,
    node_type: str,
    *,
    reason: str,
    dispatch_id: str | None = None,
) -> None:
    """Reset only the legacy action bound to this exact dispatch."""
    entry = next((entry for entry in state.hook_state.get("pending_post_node_flow") or []
                  if entry.get("decision_state") == "action_in_progress"
                  and dispatch_id and entry.get("action_dispatch_id") == dispatch_id), None)
    if entry is None:
        return
    # 退回它**进来时**的状态：人工授权的退回 action_authorized，框架顺延的退回
    # deferred_to_analysis。一律退成 action_authorized 会把"框架顺延"伪装成
    # "人工已授权"，报错文案跟着一起说谎。
    entry["decision_state"] = _prior_state(entry)
    entry["action_last_failure"] = reason[:500]
    state.append_transcript(
        "decision_action_failed",
        producing_run_id=entry.get("producing_run_id"),
        authorized_target_node=node_type,
        restored_state=entry["decision_state"],
        reason=reason[:500],
    )


def recover_interrupted_decision_actions(state: State) -> int:
    """Restore legacy unbound authorizations; accepted actions retain their handles."""
    recovered = 0
    from core import child_dispatch
    saved = child_dispatch.checkpoint(state)
    handles = list((saved or {}).get("child_dispatches", {}).values())
    for entry in state.hook_state.get("pending_post_node_flow") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("decision_state") != "action_in_progress":
            continue
        accepted_dispatch = entry.get("action_dispatch_id")
        candidates = [record for record in handles
                      if (record.get("dispatch_id") == accepted_dispatch if accepted_dispatch
                          else same_node(record["node_type"], _in_progress_target(entry))
                          and record.get("task_id") == entry.get("task_id"))]
        if candidates:
            if not accepted_dispatch and len(candidates) == 1:
                entry["action_dispatch_id"] = candidates[0]["dispatch_id"]
            continue  # retain original durable handles, including ambiguous old work
        entry["decision_state"] = _prior_state(entry)
        entry["action_last_failure"] = "parent process interrupted during authorized action"
        entry["action_recovered_at"] = datetime.now(UTC).isoformat()
        state.append_transcript(
            "decision_action_recovered_after_restart",
            producing_run_id=entry.get("producing_run_id"),
            authorized_action=entry.get("authorized_action"),
            authorized_target_node=_in_progress_target(entry),
            restored_state=entry["decision_state"],
            action_attempt_count=entry.get("action_attempt_count", 0),
        )
        recovered += 1
    return recovered


def run_has_live_executor(run_id: str) -> bool:
    """这条 run 此刻在本进程里还有没有执行者（#1164）。

    "有 run_start、没 run_end" 只说明它**没写完**，不说明它**没人在跑**：
    暂停后被框架自动作答续上的 child、正在等人答复的 child，transcript 都是这个
    形状。拿它当"被打断"去续，就是在同一个 run_id 上再起一个 loop —— 2026-09-28
    SGD 现场两个 loop 重叠了两分半，两次 finish、两个 run_end。

    答案用 Core 已有的登记，不另造一把锁：execute_node 起跑时 ``register_active``、
    终态才 ``unregister``（暂停期间保留）；暂停的 run 在 ``_PAUSED_RUNS``；有人
    在等答复的登记为 driver。三处任一在场 = 有执行者。进程死了这些登记一起消失，
    真被打断的 run 仍然判得出来、续得上。
    """
    from core.pause import find_child_state, has_driver

    return find_child_state(run_id) is not None or has_driver(run_id)


def live_same_task_children(state: State, node_type: str, task_identity: dict | None) -> list[dict]:
    """同一任务身份、**还有执行者**的子 run（#1199，#1052 验收 4）。

    `fresh` 的意思是「放弃续跑，另起一条」—— 不是「在旧的还活着的时候并排再起一条」：
    两个执行者为同一件事各写一份结果，正是 #1052 里两份互相矛盾的交付的来路。
    判据三条逐字机械：task_instance_uuid 与 task_contract_digest 都相等、没有 run_end、
    :func:`run_has_live_executor` 为真。没带身份的派发（CLI、老 run）判不了，返回空。
    「终态」以 finalize 写完为准：run_end 是 finalize 的最后一笔，没有它就不算拿到终态。
    """
    if not task_identity:
        return []
    want_uuid = str(task_identity.get("task_instance_uuid") or "")
    want_digest = str(task_identity.get("task_contract_digest") or "")
    if not want_uuid:
        return []
    from core.pause import list_active_runs, list_paused

    states = {info.run_id: info.state for info in list_active_runs()}
    states.update({ctx.run_id: ctx.state for ctx in list_paused()})
    return [{"run_id": child.run_id, "node_type": child.node_type,
             "task_instance_uuid": child.task_instance_uuid,
             "task_contract_digest": child.task_contract_digest}
            for child in states.values()
            if same_node(child.node_type, node_type) and child.session_id == state.session_id
            and child.task_instance_uuid == want_uuid and child.task_contract_digest == want_digest]


def _resolve_task_identity(state, node_type: str,
                           task_instance_uuid: str | None,
                           task_contract_digest: str | None) -> tuple[dict | None, dict | None]:
    """把派发参数里的任务身份解析成 (identity, error)。

    带了 uuid 就必须在合同账本上找得到那条 revision —— 找不到不是"先放行再说"，
    而是这次派发引用了一份不存在的授权。
    """
    uuid = str(task_instance_uuid or "").strip()
    digest = str(task_contract_digest or "").strip()
    if not uuid:
        if digest:
            return None, {"status": "error", "error_code": "task_identity_incomplete",
                          "error": "已引用合同摘要，但缺少其 task_instance_uuid；请指明所引用的任务。"}
        return None, None

    project_root = getattr(state, "project_root", None)
    if project_root is None:
        return None, {
            "status": "error",
            "error_code": "task_identity_unavailable",
            "error": "这个 run 没有 project_root，任务账本无处可读（任务是项目级的）。",
        }
    from core.task_contract import TaskContractLog
    from core.tasks import task_directory

    log_ = TaskContractLog(task_directory(state))
    revisions = log_.revisions_for(uuid)
    if not revisions:
        return None, {
            "status": "error",
            "error_code": "task_contract_missing",
            "error": (
                f"任务 {uuid[:12]}… 在合同账本上没有任何 revision。"
                "本次显式引用的合同不存在。请核对该引用；普通工作可直接用 "
                "node_type/task 委派，不需要先建立合同或预注册。"),
        }
    if digest:
        chosen = log_.get(uuid, digest)
        if chosen is None:
            return None, {
                "status": "error",
                "error_code": "task_contract_digest_unknown",
                "error": (
                    f"合同摘要 {digest[:12]}… 不在任务 {uuid[:12]}… 的链上。"
                    "摘要是精确取一条的唯一方式（这本账没有「取最新」）。"),
            }
    elif len(revisions) == 1:
        chosen = revisions[0]
    else:
        # 分叉了：**不替调用方抽签**。这正是这本账存在的理由。
        return None, {
            "status": "error",
            "error_code": "task_contract_ambiguous",
            "error": (
                f"任务 {uuid[:12]}… 有 {len(revisions)} 条合同 revision，"
                "必须用 task_contract_digest 精确指名一条。\n"
                "候选：" + "、".join(
                    f"{r.digest[:12]}…(rev{r.revision})" for r in revisions[-4:])),
        }
    # The digest identifies an immutable contract, including its recipient.
    # Unspecified targets belong to legacy contracts; do not invent one when
    # reading them. Aliases are compared without rewriting signed content.
    if chosen.target_node and not same_node(chosen.target_node, node_type):
        return None, {
            "status": "error",
            "error_code": "task_contract_target_mismatch",
            "task_instance_uuid": chosen.task_instance_uuid,
            "task_contract_digest": chosen.digest,
            "task_contract_revision": chosen.revision,
            "contract_target_node": chosen.target_node,
            "node_type": node_type,
            "child_started": False,
            "error": (
                f"合同目标为 {chosen.target_node!r}，本次却派给 {node_type!r}。"
                "未登记委派或启动 child。若承办节点选错，改用合同指定节点；"
                "若合同目标写错，使用 task(action='contract', task_id='<原任务>', "
                f"target_node={node_type!r}, parent_revision_digest={chosen.digest!r}, "
                "reason='纠正承办节点', ...) 创建明确的新 revision，保留原任务、约束和预注册绑定，"
                "再用新摘要派发。已有运行和冻结证据保持原身份；交接既有产物供核验，"
                "不要为修正合同重做已完成计算。"
            ),
        }
    return {
        "task_instance_uuid": chosen.task_instance_uuid,
        "task_contract_revision": chosen.revision,
        "task_contract_digest": chosen.digest,
    }, None



def task_identity_mismatch(info: dict, task_identity: dict | None) -> str | None:
    """这条 run 的任务身份和本次派发对得上吗；对不上返回一句人话。

    三个字段逐字相等才算对得上（#1080 验收 5）。`None` = 对得上（或本次派发
    没带身份，那时不比 —— 不比和比过了是两回事，调用方据返回值区分）。
    """
    if task_identity is None:
        return None
    pairs = (
        ("task_instance_uuid", "任务身份"),
        ("task_contract_revision", "合同版本"),
        ("task_contract_digest", "合同摘要"),
    )
    for key, label in pairs:
        want = task_identity.get(key)
        got = info.get(key)
        if want is None and got is None:
            continue
        if str(want or "") != str(got or ""):
            return (f"{label}对不上：本次派发是 {str(want or '（无）')[:16]}，"
                    f"那个 run 上记的是 {str(got or '（无）')[:16]}")
    return None


def _is_allowed_callee(parent_callable_nodes: list[str], child_node_type: str) -> bool:
    if not parent_callable_nodes:
        return False
    if "*" in parent_callable_nodes:
        return True
    return canonical_node_type(child_node_type) in {
        canonical_node_type(node) for node in parent_callable_nodes
    }


def _resolve_forward_artifacts(
    parent_state: State,
    artifact_ids: list[str],
) -> tuple[list[dict], list[str]]:
    """读父 state 里的 artifact_ids，转成 upstream_artifacts 入参格式。

    返回 (ok_artifacts, missing_ids)。
    """
    ok: list[dict] = []
    missing: list[dict] = []
    for aid in artifact_ids:
        rec = parent_state.read_artifact(aid)
        if rec is None:
            missing.append({"id": aid, "reason": "找不到这个 id"})
            continue
        # 坏记录进 missing，不抛 —— 而且要带真原因。
        #
        # `read_artifact()` 是 json.loads 裸透传，对记录形状零契约；这里原来
        # 直接 `rec["type"]`，一个手写或半截的产物文件就能让整次派发崩在
        # KeyError 上（2026-08-21 实测，一次 experiment 修复派发作废）。
        #
        # 同一个类的 bug 在**观察侧**修过：`list_artifacts` 缺字段时标
        # `malformed=True`，注释写着"让上层看得见"。但那个标记全仓零消费方 ——
        # 于是坏记录以"type=(unknown)、可转发"的样子出现在模型眼前，模型按 id
        # 转发它，动作侧照炸。观察侧修了，动作侧没跟着扫盘。
        #
        # 理由必须是真的：塞进"找不到这个 id"会让模型去 list_artifacts 核对，
        # 而那里 id 明明在 —— 报错指向假原因，模型只能原地打转。
        # 账本行缺 type/name 时 RecordStore.assemble 仍给出空串键 —— 判值不判键。
        if not rec.get("type") or not rec.get("name"):
            missing.append({
                "id": aid,
                "reason": "记录缺 type/name，不是合法 artifact（账本行可能是手写或写了一半）",
            })
            continue
        ok.append(
            {
                "type": rec["type"],
                "name": rec["name"],
                "content": rec.get("content", ""),
                # Forwarding is a provenance-preserving hop.  Omitting this block
                # makes executor fall back to "produced by the child" and silently
                # launders imported/external material after one run_node call.
                "provenance": rec.get("provenance"),
                "metadata": {
                    **(rec.get("metadata") or {}),
                    "forwarded_from_run_id": parent_state.run_id,
                    "forwarded_from_artifact_id": aid,
                },
            }
        )
    return ok, missing


def _unusable_forward_message(unusable: list[dict], *, auto: bool = False) -> str:
    """把「这些 id 用不了」说清楚 —— 分别说明每一条为什么。

    合成一句笼统的"找不到"会把两种完全不同的处境混成一种：id 真的不存在
    （去 list_artifacts 换一个）vs 文件在但记录是坏的（换 id 没用，得重新
    产出）。后者被说成前者时，模型会去核对 id、发现 id 明明在，然后原地打转。
    """
    lines = [f"  - {u['id']}：{u['reason']}" for u in unusable]
    head = ("自动选中的上游产物里有用不了的" if auto
            else "forward_artifact_ids 里有用不了的")
    tail = ("可用 list_artifacts 核对现有记录。已有结果不需要为修正记录重新计算。"
            "原始项目文件仍可直接读取；本次没有启动子节点。")
    return f"{head}：\n" + "\n".join(lines) + f"\n{tail}"


def _auto_resolve_required_inputs(
    parent_state: State,
    required_types: list[str],
) -> tuple[list[str], dict[str, list[str]], list[str]]:
    """Select only unique records; list unresolved candidates without guessing."""
    auto_ids: list[str] = []
    ambiguous: dict[str, list[str]] = {}
    missing_types: list[str] = []

    if not required_types:
        return auto_ids, ambiguous, missing_types

    by_type: dict[str, list[str]] = {}
    for a in parent_state.list_artifacts():
        # 坏记录不参与自动选料（同 _resolve_forward_artifacts）。list_artifacts
        # 对缺字段的记录会标 malformed 并把 type 填成 "(unknown)"，如实标注而不
        # 是丢掉 —— 这里据此过滤，不再自己 read_artifact 复核一遍。
        if a.get("malformed"):
            continue
        rec_type = a.get("type")
        if not rec_type or rec_type == "(unknown)":
            continue
        by_type.setdefault(rec_type, []).append(a["id"])

    for req_type in required_types:
        # list_artifacts 是升序，末位最新 → 倒过来就是"最新优先"
        candidates = list(reversed(by_type.get(req_type, [])))
        if not candidates:
            missing_types.append(req_type)
            continue
        if len(candidates) == 1:
            auto_ids.append(candidates[0])
        else:
            ambiguous[req_type] = candidates

    return auto_ids, ambiguous, missing_types


def _canonical_input_selection(
    parent_state: State,
    node_type: str,
    required_types: list[str],
) -> tuple[list[str], dict | None]:
    """Return unique selections plus nonblocking unresolved-input facts."""
    if not required_types:
        return [], None
    auto_ids, ambiguous, missing = _auto_resolve_required_inputs(parent_state, required_types)
    if not ambiguous:
        return auto_ids, None
    diagnostic = {
        "kind": "input_selection_unresolved", "node_type": node_type,
        "candidates": ambiguous, "missing_types": missing,
        "note": "同类材料有多份，框架没有选定其权威性或科学支持；可读取共享项目全部材料，结合实际任务核查。",
    }
    parent_state.append_transcript("input_selection_unresolved", child_node_type=node_type,
                                   candidates=ambiguous)
    return auto_ids, diagnostic


# ── 后台子节点（2026-07-09，R1 异步基座 v1）─────────────────────────────────
# 科研任务的时间常数（小时~天）与对话（秒）本质不匹配：同步 run_node 会把对话
# 冻结几十分钟。background=true 让 child 在进程内后台跑（同 dreaming 的模式），
# 对话立即返回；完成/暂停/失败事件走两条路：
#   1. _CHILD_EVENT_SINK —— chat.py 注册的打印回调（用户即时看到）
#   2. parent hook_state['injected_messages'] —— 下一轮注入（模型也看到，
#      保持"用户可见 = 模型可见"不变量）
# 限制（诚实声明）：进程内后台 ≠ daemon —— 终端关掉 child 就死（崩溃遗留由
# chat.py 启动扫描兜底）。真正跨进程 detach 是后续 RFC 的事。

_CHILD_EVENT_SINK = None
# 后台 child pause 后的续跑上下文：child_run_id → 完成 bookkeeping 所需信息
_BG_PAUSED_CONTINUATIONS: dict[str, dict] = {}


def set_child_event_sink(fn) -> None:
    """chat.py 注册 fn(event: dict)；event.kind ∈ completed/paused/failed。"""
    global _CHILD_EVENT_SINK
    _CHILD_EVENT_SINK = fn


def _notify_child_event(event: dict) -> None:
    if _CHILD_EVENT_SINK is None:
        return
    try:
        _CHILD_EVENT_SINK(event)
    except Exception:
        pass


def _inject_to_parent(parent_state: State, content: str, source: str) -> None:
    parent_state.hook_state.setdefault("injected_messages", []).append(
        {
            "content": content,
            "source": source,
        }
    )


# ── v3.7 派发时重复失败检测（与 chat.py 的轮间熔断互补）──────────────────────
# 阈值：警告后仍可再试一次，第 4 次直接拒绝派发。env 可调。
# ⚠️ 这个集合只回答"该不该**机械重派**"（瞬态故障，重跑本身就是有效扰动）。
# "该不该**计入卡死统计**"是另一个问题，真相源在
# run_history.EXTERNAL_FAILURE_CATEGORIES（含框架门禁 —— 确定性失败，
# 不计入统计但也**绝不能**机械重派，原样重跑必然再撞同一道门）。
#: 成因在 provider / 基础设施侧、且值得**原地机械重试**的失败类别。
#: 与 `EXTERNAL_FAILURE_CATEGORIES`（"算不算节点的账"）是两个问题：门禁拒绝
#: 属于后者但不属于这里（原样重跑必然再撞）。
_INFRA_FAILURE_CATEGORIES = frozenset({
    "provider_tool_call_protocol_error",
    "provider_unavailable",        # 断流 / 超时打穿重试预算（#480）
})
_INFRA_RETRY_MAX = int(os.getenv("HARNESS_INFRA_RETRY_MAX", "2") or 2)

def _child_produced_artifacts(summary: dict, imported: list[dict]) -> list[dict]:
    """子 run **自己产出**的 artifact —— v1/v2 单一口径。

    这个事实有三个消费方（flow entry 的 artifact_ids、reviewer 有没有交
    critique、交付判定），此前各读各的：都读裸 `imported`。而 v2 下 imported
    恒为空（交付方式是写自己的 Git 目录，不再往父 state 搬副本），于是：
      - flow entry 的 artifact_ids 永远是空的
      - reviewer 明明产出了 review_critique，账本却记 failed_awaiting_human，
        再按"账本优先于传参"把调用方传来的**真实存在**的 critique id 推翻
        （E2E v11 实测：hypothesis→reviewer→curator 三步全绿，卡在这里出不去）

    v1 优先用 imported（父 state 视角的 id，语义一字不变），v2 回落到子 run
    自己的 summary.artifacts。同一个事实，一处推导。
    """
    if imported:
        return [a for a in imported if isinstance(a, dict)]
    return [a for a in (summary.get("artifacts") or []) if isinstance(a, dict)]


def _automatic_delivery_record(record: dict | None, run_id: str | None) -> bool:
    """Select current output candidates without controlling access or completion.

    Historical/intermediate records remain readable and explicitly reviewable.
    This view never creates a review, a permission or a scientific verdict.
    """
    if not isinstance(record, dict):
        return False
    producer = record.get("produced_by_run_id")
    from core.artifact_delivery import submission_status
    submission = submission_status(record)
    if submission["registered"]:
        producer = submission["submitted_by_run_id"]  # an explicit revision retains its original provenance
    if producer and run_id and producer != run_id:
        return False
    metadata = record.get("metadata") or {}
    return record.get("type") == "review_critique" or metadata.get("deliverable") is not False


def _child_delivery_view(state: State, summary: dict, imported: list[dict]) -> tuple[list[dict], list[str]]:
    """Read actual records for a non-authoritative current-delivery view.

    Excluded historical/intermediate candidates remain in the complete child
    artifacts and workspace paths. File-only drafts need no registration.
    """
    from core.ledger import RecordStore

    child_dir = Path(summary["state_dir"]) if summary.get("state_dir") else None
    child_store = (RecordStore(child_dir / "artifacts", child_dir / "records.jsonl")
                   if child_dir else None)
    eligible: list[dict] = []
    excluded_paths: set[Path] = set()
    root = getattr(state, "project_worktree", None)
    root = Path(root).resolve() if root else None
    for artifact in _child_produced_artifacts(summary, imported):
        aid = artifact.get("id")
        if not aid:
            continue
        record = state.read_artifact(aid)
        path = state.find_artifact_path(aid) if record else None
        if record is None and child_store is not None:
            record = child_store.record(aid)
            head = child_store.head(aid)
            path = child_store.abs_path(head) if head else None
        if _automatic_delivery_record(record, summary.get("run_id")):
            artifact = {key: value for key, value in artifact.items()
                        if key not in {"submitted_observation", "review_opinion", "manuscript_evidence"}}
            if (root and state.node_type == "_orchestrator" and record.get("type") == "manuscript"
                    and artifact.get("version") == record.get("version")
                    and artifact.get("content_hash") == record.get("content_hash")):
                from core.science_evidence import manuscript_evidence
                pin = {"artifact_id": aid, "version": record["version"], "content_hash": record["content_hash"]}
                if evidence := manuscript_evidence(state, summary.get("run_id"), record, pin):
                    artifact["manuscript_evidence"] = evidence
            if record.get("type") == "review_critique":
                from core.artifact_provenance import true_producer
                from core.review_revision import native_critique
                try:
                    checked, opinion = native_critique(state, aid, record.get("version"),
                        allow_project_manuscript=state.node_type == "_orchestrator")
                except ValueError:
                    pass  # An unbound or other kind of review is still an available artifact.
                else:
                    if true_producer(checked) == ("_reviewer", summary.get("run_id")):
                        artifact["review_opinion"] = {
                            "artifact_id": aid, "version": checked["version"], "content_hash": checked["content_hash"],
                            **{key: opinion[key] for key in ("review_subject", "review_scope", "verdict",
                                                             "unverified_checks") if key in opinion},
                        }
            from core.artifact_delivery import delivery_metadata
            metadata = delivery_metadata(record)
            fields = metadata.get("handoff_fields")
            if isinstance(fields, list) and fields:
                from core.artifact_delivery import submission_status
                submission = submission_status(record)
                if submission.get("registered") and submission.get("submitted_by_run_id") == summary.get("run_id"):
                    facts = {key: metadata[key] for key in fields if isinstance(key, str) and key in metadata}
                    artifact = {**artifact, "submitted_observation": {
                        "artifact_id": aid, "version": record.get("version"), "content_hash": record.get("content_hash"),
                        "facts": facts}}
            eligible.append(artifact)
            continue
        if record is None:
            continue
        if path is not None:
            excluded_paths.add(Path(path).resolve())
        # A historical final may point at a live PDF that this run rewrote.
        # Only explicit intermediates also exclude their output attachments.
        if (record.get("metadata") or {}).get("deliverable") is not False:
            continue
        # These are output attachments, not the source/evidence manifest.
        for key in ("pdf_path", "pages_path"):
            value = (record.get("metadata") or {}).get(key)
            if isinstance(value, str) and value:
                attachment = Path(value)
                if attachment.is_absolute():
                    excluded_paths.add(attachment.resolve())
                elif root:
                    excluded_paths.add((root / attachment).resolve())
    paths = list((summary.get("project_workspace") or {}).get("paths") or [])
    if root:
        paths = [path for path in paths if (root / path).resolve() not in excluded_paths]
    return eligible, paths



def _prior_runs_of(state: State, node_type: str, *, limit: int = 60) -> list[run_history.RunRecord]:
    """本 project 内某 node_type 的历史 run，新→旧。口径见 core.run_history。"""
    return run_history.load_project_runs(state, node_type=node_type, limit=limit)


def _baseline_run(
    state: State,
    node_type: str,
    prior: list[run_history.RunRecord] | None = None,
) -> run_history.RunRecord | None:
    """修订基线用哪一次 —— note 和 read_own_prior_attempt **必须走同一个入口**。

    PR#198 只改了 note 的选择，工具默认还读最近那次，于是节点照着 note 里的 id
    去读，连报两次"这个 run 里没有该 artifact"。这就是为什么它现在只有一处实现。
    """
    if prior is None:
        prior = _prior_runs_of(state, node_type)
    try:
        from core.loader import load_harness as _lh

        required = _lh(node_type).required_output_artifact_types or []
    except Exception:
        required = []
    return run_history.best_attempt(prior, node_type, required)


def _revision_baseline_note(state: State, node_type: str) -> dict | None:
    """重新调起 node_type 时，给它一份"上一版在哪、上次挂在哪"的清单。

    只在**上一次是失败**时给：上一次成功的话本次多半是新一轮工作，不是修订。
    见文件末尾 _read_own_prior_attempt 的根因说明（E2E-3：改一个 bib 条目被做成
    50 轮 4.3M token 的完整重做）。
    """
    if node_type.startswith("_"):
        return None
    prior = _prior_runs_of(state, node_type)
    if not prior:
        return None
    if prior[0].is_completed:
        return None  # 上一次干净成功 → 这是新一轮工作，不是修订

    last = _baseline_run(state, node_type, prior)
    if last is None:
        return None
    arts = [a for a in last.artifacts if isinstance(a, dict) and a.get("id")]
    _is_latest = last.run_id == prior[0].run_id
    lines = [
        f"你在本项目里已经跑过 {len(prior)} 次。走得最远的一次是 run "
        f"`{last.run_id}`（status={last.status}"
        + ("" if _is_latest else "，**不是最近那次** —— 最近那次进展更少")
        + "）。**没有从零开始的必要** —— 它的产物还在：",
    ]
    lines += [f"  - `{a['id']}`（type={a.get('type')}）" for a in arts[:15]]
    lines.append("用 `read_own_prior_attempt(artifact_id=...)` 读回来，**在它基础上改**。")
    lines.append("⚠️ 从零重做是**默认的错误做法**：它会丢掉上一版已经做对的部分，往往越改越差。")
    # v3.7.2b：这个基线机制本身带一个科学性风险 —— 它在鼓励复用。对产出**测量
    # 数据**的节点（experiment / data），"别从零开始"很容易被读成"沿用上次的
    # 结果"。E2E-3 现场就选中了一个带 clean_results / experiment_log /
    # repro_bundle 的 completed run 当基线。所以护栏跟基线**同时**给，不能等
    # 下游 QC 去抓。
    lines.append(
        "⚠️ 基线只对**同一个任务的修订**有效。如果本次的研究问题 / 假设 / 条件"
        "与上一版不同，它就**不适用** —— 老老实实重新做。"
    )
    lines.append(
        "⚠️ 基线里的**测量结果与数据**（experiment_log / clean_results / "
        "repro_bundle 等）**不得**当成本次新产生的结果。确有理由复用，必须在"
        "产物里显式写明来源 run id 与复用理由 —— 沉默复用等于伪造。"
    )
    # `failed_checks`：消费方（revision_baseline_injected 事件）读这个键。QC 判定层
    # 已随 #627 退场，不再有"失败检查清单"这个概念 —— 诚实值是上一版的失败类目
    # （若失败）或空表。此前这个键**根本没产出**，而消费方 `_baseline["failed_checks"]`
    # 硬取 → 每次重新调起节点都 KeyError（E2E v29 实测：writing 拿到 freeze 工具后
    # 一去重调就崩在这，manuscript 冻不了）。构造方漏一个键、消费方硬取一个键，
    # 契约两头对不上 —— 补齐它，消费侧也改 .get 兜底。
    failed = [
        x for x in (getattr(last, "failure_category", None),
                    getattr(last, "failure_subcategory", None)) if x
    ]
    return {
        "note": "\n".join(lines),
        "run_id": last.run_id,
        "n_artifacts": len(arts),
        "failed_checks": failed,
    }


def _is_retryable_infra_failure(summary: dict) -> bool:
    """后端协议抽风、且这一轮**什么都没干成** → 值得原地重试。

    E2E-3 实测：postprocess 起来后第 1 turn 就收到 7 个 completion token 的空
    回复（finish_reason=stop、content=""、tool_calls=[]），框架正确判成
    `provider_tool_call_protocol_error/dsml_leak`，但这个"基础设施打嗝"被当成
    节点失败原样交回 orchestrator，orchestrator 据此判 blocked 停掉了整个自主
    run。基础设施故障应由框架自己吞掉重试，不该消耗 orchestrator 的决策预算，
    更不该终止 run。

    只在**零产出**时重试：已经产出了 artifact 的 run 重跑一遍既浪费又可能覆盖
    已有成果。

    "零产出"的判据是 `produced_artifact_types`（executor 用完成度门禁那一份
    `produced_types` 算的，已排除 ghost 与转发件），**不是** tool_call_count。
    issue #253（jicq E2E 实测）：literature 跑了 8 轮检索、一个 artifact 都没
    落地就撞上 provider 空停 —— 检索是只读的，重跑什么都毁不掉，但旧判据
    `tool_call_count == 0 and turns <= 2` 把它挡在门外，于是这次基础设施打嗝被
    原样当成节点失败交回 orchestrator。工具调用次数只是"干没干活"的代理量，
    真正该问的是"有没有留下值得保住的东西"。

    老 summary（或测试里手搓的 dict）没有这个字段 → 退回旧代理量，保守不放宽。
    """
    if summary.get("status") == "completed":
        return False
    if summary.get("failure_category") not in _INFRA_FAILURE_CATEGORIES:
        return False
    produced = summary.get("produced_artifact_types")
    if produced is None:
        return int(summary.get("tool_call_count") or 0) == 0 and int(summary.get("turns") or 0) <= 2
    return not produced


def _review_target(node_type: str, artifact_ids: list[str]) -> str:
    """派审对象 = 节点声明的交付物，不是产物列表第一项。

    2026-09-17 实测（yuankk 的 astra-simv2）：writing 先 stage 图再存稿，产物列表
    第一项是 writing_asset_receipt，终稿两次 reviewer 审的都是那张收据，决策包据此
    推荐 PROCEED。候选类型先取 harness 的 expected_outputs 目录，兼容旧的
    required_output_artifact_types；这些只是选件提示，不授予执行或结束资格。
    按目录顺序在本轮产物里找第一份匹配的（id 形如 <type>__<name>）；一份都没有
    才退回列表第一项，并且这种退回本身就是一条事实（见 transcript）。
    """
    try:
        from core.loader import load_harness
        wanted = load_harness(node_type).output_types
    except Exception:  # noqa: BLE001
        wanted = []
    for t in wanted:
        for a in artifact_ids:
            if str(a).startswith(f"{t}__"):
                return str(a)
    return str(artifact_ids[0])


async def _execute_with_infra_retry(state: State, node_type: str, exec_kwargs: dict) -> dict:
    """execute_node + 基础设施故障机械重试（见 _is_retryable_infra_failure）。

    委派登记（note_delegated_workspace）在工具入口做过：它现在只给事后
    见证降噪（子节点写自己目录不该被报成父的越界写），没有执法动作。
    """
    from core.executor import execute_node

    from core import child_dispatch

    def on_state_ready(child):
        child_dispatch.bind(state, exec_kwargs.get("parent_dispatch_id"), child)
        exec_kwargs["resume_run_id"] = child.run_id

    exec_kwargs["on_state_ready"] = on_state_ready
    return await _execute_with_infra_retry_inner(state, node_type, exec_kwargs, execute_node)


async def _execute_one(state: State, node_type: str, exec_kwargs: dict,
                       execute_node, attempt: int) -> dict:
    """跑一次子节点。provider 断流会**抛异常**而不是返回 summary —— 接住它。

    ## 为什么这里要接（issue #480）

    LLM provider 的 ReadError / RemoteProtocolError / ReadTimeout 打穿重试预算
    之后，`execute_node` 写完 summary.json 就 re-raise。异常沿着工具调用往上冒，
    于是这一层的机械重试**根本没机会看到它**：`_is_retryable_infra_failure` 读的
    是 summary 的 `failure_category`，而这条路上压根没有 summary 可读。

    实测后果（jicq 流体力学多轮 E2E）：literature / hypothesis 在没产出任何
    产物的情况下被一次接口抖动打死，orchestrator 只看到一段 traceback，
    继续 continuous 空转等待。

    executor 已经把这次失败写成 `failure_category=provider_unavailable` 的
    summary 落盘了 —— 这里把它读回来，异常路径于是和返回路径合流，走同一套
    有限重试。读不回来就退回一份最小的等价 summary，绝不把异常吞掉。
    """
    from core.llm import describe_provider_error, is_transient_provider_error

    try:
        return await execute_node(**exec_kwargs)
    except Exception as exc:                        # noqa: BLE001
        if not is_transient_provider_error(exc) or attempt >= _INFRA_RETRY_MAX:
            raise                                   # 非 provider 故障 / 重试用尽：行为不变
        state.append_transcript(
            "run_node_provider_unavailable",
            node_type=node_type,
            attempt=attempt,
            error=describe_provider_error(exc),
        )
        run_id = exec_kwargs.get("resume_run_id")
        try:
            summary = json.loads((state.root.parent / run_id / "summary.json").read_text(encoding="utf-8")) if run_id else None
        except (OSError, ValueError):
            summary = None
        if summary is not None:
            return summary
        # 读不回来（summary 也没写成）→ 最小等价件。**不写 produced_artifact_types**：
        # 缺这个字段时 `_is_retryable_infra_failure` 退回旧代理量，宁可保守也
        # 不要凭空断言"这一轮什么都没产出"。
        return {
            "status": "error",
            "failure_category": "provider_unavailable",
            "failure_subcategory": type(exc).__name__,
            "provider_error": describe_provider_error(exc),
            "tool_call_count": 0,
            "turns": 0,
        }


def _resumable_generation(state, node_type, exec_kwargs, summary):
    """Only continue an interrupted model call from the same settled dispatch."""
    interrupted = summary.get("interrupted_model_request") or {}
    run_id = exec_kwargs.get("resume_run_id")
    if (summary.get("failure_category") != "provider_unavailable" or not isinstance(interrupted, dict)
            or summary.get("error_type") not in {"ReadTimeout", "ReadError", "RemoteProtocolError"}
            or not summary.get("has_checkpoint")
            or not run_id or summary.get("run_id") != run_id or interrupted.get("run_id") != run_id):
        return False
    try:
        saved = json.loads((state.root.parent / run_id / "messages_checkpoint.json").read_text(encoding="utf-8"))
        dispatch = exec_kwargs.get("parent_dispatch_id")
        if not dispatch or saved.get("settled_parent_dispatch_id") != dispatch or saved.get("node_type") != node_type:
            return False
        if node_type == "writing":
            owner = (saved.get("hook_state") or {}).get("_node_work_owner") or {}
            if owner.get("node_type") != "writing" or not owner.get("request_identity"):
                return False
        return (saved.get("run_id") == run_id and saved.get("session_id") == state.session_id
                and saved.get("project_id") == state.project_id and type(saved.get("turn")) is int
                and interrupted.get("turn") == saved["turn"] + 1 and bool(saved.get("messages"))
                and not saved.get("tool_dispatch") and not saved.get("tool_dispatches")
                and not saved.get("child_dispatches"))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


async def _execute_with_infra_retry_inner(
    state: State, node_type: str, exec_kwargs: dict, execute_node
) -> dict:
    summary = await _execute_one(state, node_type, exec_kwargs, execute_node, 0)
    for attempt in range(1, _INFRA_RETRY_MAX + 1):
        resume_generation = attempt == 1 and _resumable_generation(state, node_type, exec_kwargs, summary)
        if not resume_generation and not _is_retryable_infra_failure(summary):
            break
        # A host-owned read that already performed real operations and exhausted
        # the agent loop's blank-response retries has an observed terminal result.
        # Reopening that child starts the entire read again and strands its caller.
        from core import runtime_phase
        phase_key = runtime_phase.current(state)
        if (phase_key and (summary.get("loop_terminal") or {}).get("cause") == "provider_void"
                and (summary.get("tool_call_count") or 0) > 0):
            phase = runtime_phase.load(state)["phases"].get(phase_key) or {}
            if (phase.get("intent") or {}).get("read_only") is True:
                state.append_transcript("runtime_read_returned_provider_failure", phase_key=phase_key,
                    node_type=node_type, child_run_id=summary.get("run_id"))
                break
        from core.research_deadline import ResearchTimeExpired, remaining, wall_window
        seconds = remaining(state)
        delay = min(2**attempt, 8)
        if seconds is not None and seconds <= delay:
            break
        try:
            async with wall_window(state):
                await asyncio.sleep(delay)
        except ResearchTimeExpired:
            break
        state.append_transcript(
            "run_node_infra_retry",
            node_type=node_type,
            attempt=attempt,
            failed_run_id=summary.get("run_id"),
            continued_settled_turn=resume_generation,
            failure_subcategory=summary.get("failure_subcategory"),
        )
        summary = await _execute_one(state, node_type, exec_kwargs, execute_node, attempt)
        # Per-invocation tool counters reset on resume. A second disconnect
        # before the next tool must not masquerade as an empty first attempt.
        if resume_generation:
            break
    if summary.get("failure_category") == "provider_unavailable":
        # 归因句由框架定死，不留给模型发挥。2026-08-20 实测：结果里明明带着
        # failure_category=provider_unavailable，调度器仍向用户转述成"被框架
        # 错误打断"——模型服务的锅扣在了框架头上。机械事实要以不可误读的
        # 形态送到调用方嘴边（结果只给类别码 = 逼模型自己造句）。
        summary.setdefault(
            "failure_human",
            "上游模型服务不可用（{sub}）——供应商侧故障，不是研究框架或"
            "平台错误；已产出的工作保留在盘上。".format(
                sub=summary.get("failure_subcategory") or "连接中断"),
        )
    return summary


def _node_inputs_as_object(raw: Any) -> tuple[dict | None, dict | None]:
    """把调用方给的 node_inputs 收成对象；收不成就拒，不当成"没给"（#1165）。

    合法形状只有三种：缺省（None）、对象、能解析成**对象**的 JSON 字符串（部分
    模型把对象序列化成字符串传，这条兼容一直在）。返回 ``(值, None)`` 或
    ``(None, 拒绝信封)``。

    曾经的写法是解析失败就 ``node_inputs = None``，往下 ``if node_inputs and …``
    的契约检查整段跳过，派发时 ``None`` 再变 ``{}`` —— 一份**坏掉的输入**被
    冒充成**没有输入**，子节点照常起。实测（FVCOM，09-28）：父节点被 background
    拒了一次，重试时整包重写参数，丢了 experiment_spec、末尾少一个 ``}``；子节点
    拿着空输入去编了一个没人指定的版本，最后 finish 因为"没有原始任务文本"被拒
    五次，只能 blocked 收尾。

    拒在**任何副作用之前**：偏离记账、委派登记、子 run 都还没发生，重发是干净的。
    """
    if raw is None or isinstance(raw, dict):
        return raw, None
    value: Any = raw
    code = problem = ""
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError as e:
            code = "node_inputs_invalid_json"
            problem = (f"node_inputs 是一个解析不了的 JSON 字符串（{e}；"
                       f"共 {len(raw)} 个字符）")
    if not code and not isinstance(value, dict):
        code = "node_inputs_not_object"
        problem = (f"node_inputs 必须是对象（键 → 值），收到的是 "
                   f"{type(value).__name__}")
    if not code:
        return value, None
    return None, {
        "status": "error",
        "error_code": code,
        "error": (
            f"{problem}。**没有启动子节点**，这次调用什么都没记。\n"
            "已有结构化输入可用 node_inputs_file 指向原 JSON/YAML 文件，由运行时读取；"
            "普通委派可用 task 简述本次工作，子节点直接读取共享项目材料。"
            "未执行的坏输入不会被当成空输入，也不需要逐字重抄整包材料。"
        ),
    }


def _resolve_deliverable(
    state: State, child: NodeHarness, raw: dict | None, read_only: bool,
) -> tuple[dict | None, dict | None]:
    """Bind a named file to a declared output before starting the child."""
    from core.project_workspace import ProjectWorkspaceError, validate_deliverable_projection
    from core.side_effect_contract import dispatch_promise, refuse_user_source_write

    if raw is None:
        return None, None
    fields = raw if isinstance(raw, dict) else {}
    kind = fields.get("artifact_type")
    path = fields.get("path")
    kind = canonical_artifact_type(kind.strip()) if isinstance(kind, str) else ""
    path = path.strip() if isinstance(path, str) else ""
    if not path or kind not in child.output_types:
        return None, {
            "status": "error", "error_code": "invalid_deliverable",
            "error": f"请提供项目相对路径 path 和 {child.node_type} 声明的 artifact_type。"
                     "没有指定文件要求时省略 deliverable。",
            "available_artifact_types": list(child.output_types),
        }
    if state.project_worktree is not None:
        try:
            path = validate_deliverable_projection(state.project_worktree, child.node_type, path)
            refuse_user_source_write(dispatch_promise(state, read_only), path)
        except ProjectWorkspaceError as exc:
            return None, {"status": "error", "error": str(exc)}
    return {"artifact_type": kind, "path": path}, None


def _assessment_call(state: State, ref: str, task: str | None) -> bool:
    """Only the coordinator's current, checkpointed run_node call can select an assessment."""
    from core import child_dispatch, runtime_phase
    from core.tool_call_recovery import parse_tool_arguments

    call_id = state.hook_state.get("_current_tool_call_id_being_executed")
    if not call_id or runtime_phase.current(state) is not None:
        return False
    saved = child_dispatch.checkpoint(state) or {}
    if (saved.get("tool_dispatch") != call_id or saved.get("run_id") != state.run_id
            or saved.get("session_id") != state.session_id or saved.get("project_id") != state.project_id):
        return False
    expected = {"node_type": "analysis", "assessment_ref": ref}
    if task is not None:
        expected["task"] = task
    # A provider may reuse a call ID after the earlier exchange has settled.
    for message in reversed(saved.get("messages") or []):
        if message.get("role") == "tool" and message.get("tool_call_id") == call_id:
            return False
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            if call.get("id") == call_id:
                fn = call["function"]
                return fn.get("name") == "run_node" and parse_tool_arguments(fn.get("arguments")) == expected
    return False


def _active_background(state, owner, replan, task_id, child_args):
    """A repeated assignment during a live check-in already has an executor."""
    active = {task.get_name() for task in state.execution.tasks if not task.done()}
    for key, record in getattr(state, "_child_dispatches", {}).items():
        original = record.get("background_owner") or {}
        # A host recovery may change the RPC id while retaining this exact intake.
        same_intake = (owner["intake"] and original.get("session") == owner["session"]
                       and original.get("intake") == owner["intake"])
        if (f"child-dispatch:{key}" in active and record.get("background")
                and (original == owner or same_intake) and record.get("replan_stage") == replan
                and record.get("task_id") == task_id
                and record.get("execution") == dict(child_args, parent_dispatch_id=key)):
            state.append_transcript("background_dispatch_reused", dispatch_id=key,
                                    child_run_id=record.get("child_run_id"))
            return dict(status="started_background", child_node_type=record["node_type"],
                        child_run_id=record.get("child_run_id"), dispatch_id=key, new_child_started=False,
                        note="该任务仍在后台执行，未重复提交。先推进独立的研究，返回后核对原任务结果。")


async def _run_node_tool(
    state: State,
    node_type: str,
    node_inputs: dict | None = None,
    task: str | None = None,
    node_inputs_file: str | None = None,
    forward_artifact_ids: list[str] | None = None,
    background: bool = False,
    curate_artifact_ids: list[str] | None = None,
    task_id: str | None = None,
    resume_run_id: str | None = None,
    deliverable: dict | None = None,
    planned_stop_authorized: bool = False,
    planned_stop_note: str = "",
    read_only: bool = False,
    read_only_note: str = "",
    task_constraints: dict | None = None,
    task_instance_uuid: str | None = None,
    task_contract_digest: str | None = None,
    resource_budget: dict | None = None,
    verification_depth: str | None = None,
    assessment_ref: str | None = None,
    **_: Any,
) -> dict:
    """工具实现。延迟 import 避免循环依赖。"""
    from core.llm import LLMClient
    from core.loader import load_harness
    from core.project_workspace import note_delegated_workspace

    node_type = canonical_node_type(node_type)
    if node_type == "editor":
        from core.runtime_phase import current
        if state.node_type != "writing" or not current(state) or not read_only:
            return {"status": "error", "error_code": "editor_assignment_required",
                    "error": "Only Writing can hand the editor a frozen read-only assignment."}
    if "pending_post_node_flow" in state.hook_state:
        for entry in state.hook_state["pending_post_node_flow"] or []:
            if isinstance(entry, dict):
                entry.update(canonical_node_fields(entry))

    # ── node_inputs 先收成对象，收不成就拒（#1165）──────────────────────────
    # 必须是第一步：下面的偏离记账、委派登记都读它、也都有副作用。坏输入要在
    # 这些发生之前被说出来，而不是被当成"没给"一路放到子节点。
    node_inputs, _inputs_refusal = _node_inputs_as_object(node_inputs)
    node_inputs = canonical_node_fields(node_inputs, recursive=False)
    if _inputs_refusal is not None:
        state.append_transcript(
            "run_node_inputs_rejected", node_type=node_type,
            error_code=_inputs_refusal["error_code"])
        return _inputs_refusal

    # Recover the accepted dispatch before rereading a mutable/deleted source
    # file. Accepted bytes already belong to its normal dispatch checkpoint.
    if verification_depth:
        from core.delegation_inputs import field_conflict
        if conflict := field_conflict(node_inputs, "verification_depth", verification_depth):
            return conflict
        node_inputs = {**(node_inputs or {}), "verification_depth": verification_depth}
    requested_input_source = {"node_inputs": node_inputs, "task": task,
                              "node_inputs_file": node_inputs_file}
    if assessment_ref is not None:
        requested_input_source["assessment_ref"] = assessment_ref
    recovering_call = getattr(state, "_recovering_child_call", None)
    if recovering_call:
        from core import child_dispatch
        saved = child_dispatch.checkpoint(state)
        candidates = [record for record in (saved or {}).get("child_dispatches", {}).values()
                      if record.get("call_id") == recovering_call
                      and same_node(record["node_type"], node_type)
                      and record.get("requested_input_source", {
                          "node_inputs": record.get("requested_inputs"), "task": None,
                          "node_inputs_file": None}) == requested_input_source
                      and record.get("slot") == _.get("_call_slot")]
        if len(candidates) == 1:
            return await _resume_child_dispatch(state, candidates[0])
        if len(candidates) > 1:
            raise ValueError("More than one original child matches this nested dispatch")

    from core.research_deadline import closing
    if closing(state):
        return {"status": "incomplete", "reason": "research_deadline", "new_child_started": False}
    # Nested calls (including typed tools) do not all pass through the public
    # registry. Only a saved dispatch above may rejoin its own interrupted work.
    if research_isolation.active(state) and research_isolation.blocked(state, "run_node", {
            "node_type": node_type, "node_inputs": node_inputs, "task": task,
            "node_inputs_file": node_inputs_file, "resume_run_id": resume_run_id,
            "forward_artifact_ids": forward_artifact_ids, "task_id": task_id,
            "task_instance_uuid": task_instance_uuid, "read_only": read_only}):
        return _deferred_child()

    # Only the coordinator's explicit handoff can select evidence. Never
    # discover candidates in an input file, task prose or inferred defaults.
    paths = (node_inputs or {}).get("material_paths")
    selected_for_handoff = [ref for group in (forward_artifact_ids, paths)
                            if isinstance(group, list) for ref in group if isinstance(ref, str)]
    assessment_subject = None
    if assessment_ref is not None:
        from core import result_review
        from core.side_effect_contract import promised_read_only

        # The reference selects a host-verified question. The caller may add
        # context but cannot replace its evidence, permissions or constraints.
        if (state.node_type != "_orchestrator" or node_type != "analysis"
                or not isinstance(assessment_ref, str) or not assessment_ref.strip()
                or (task is not None and (not isinstance(task, str) or not task.strip()))
                or any((node_inputs, node_inputs_file, forward_artifact_ids, background, curate_artifact_ids,
                        task_id, resume_run_id, deliverable, planned_stop_authorized, planned_stop_note,
                        read_only, read_only_note, task_constraints, task_instance_uuid,
                        task_contract_digest, resource_budget, verification_depth, _))
                or promised_read_only(state) or not _assessment_call(state, assessment_ref, task)):
            return {"status": "error", "error_code": "invalid_assessment_dispatch", "child_started": False,
                    "error": "Only a current coordinator run_node call may select an assessment. "
                             "Use node_type='analysis', assessment_ref and optionally task, with no overrides."}
        try:
            assessment_subject, inputs, forward_artifact_ids = result_review.select(state, assessment_ref)
        except result_review.AssignmentChanged as exc:
            return {"status": "error", "error_code": "assessment_changed",
                    "error": str(exc), "child_started": False}
        node_inputs = result_review.assignment_inputs(state, assessment_subject, inputs, task)
        task = None
    from core.delegation_inputs import resolve as resolve_delegation_inputs
    node_inputs, input_file_observation, input_error = resolve_delegation_inputs(
        state, node_inputs, task=task, inputs_file=node_inputs_file)
    if input_error is not None:
        return input_error
    if "assessment_ref" in (node_inputs or {}):
        return {"status": "error", "error_code": "invalid_assessment_dispatch", "child_started": False,
                "error": "Select an assessment only with the top-level assessment_ref of run_node."}
    if node_type == "writing" and (node_inputs or {}).get("revision_action") and resume_run_id != "fresh":
        from nodes.writing.work_owner import author_for_review
        author = author_for_review(state, node_inputs["revision_action"])
        if author and resume_run_id and author != resume_run_id:
            return {"status": "error", "error": "This native critique belongs to a different Writing child.",
                    "review_author_run_id": author, "new_child_dispatched": False}
        if not resume_run_id and not author:
            return {"status": "error", "error": "Cannot identify this caller's Writing child from the native critique. Supply the original resume_run_id.",
                    "new_child_dispatched": False}
        resume_run_id = resume_run_id or author
    if input_file_observation:
        state.append_transcript("run_node_input_file_read", node_type=node_type,
                                **input_file_observation)

    # Business inputs belong to node_inputs. Unknown legacy control keywords
    # remain compatible, but declared child inputs must never disappear in **_.
    if _:
        try:
            declared = load_harness(node_type).expected_inputs or {}
        except FileNotFoundError:
            declared = {}
        misplaced = sorted(set(_) & set(declared))
        if misplaced:
            conflicts = [key for key in misplaced
                         if key in (node_inputs or {}) and node_inputs[key] != _[key]]
            if conflicts:
                return {"status": "error", "error_code": "node_inputs_conflict",
                        "error": f"同一业务字段在两处有不同值：{', '.join(conflicts)}。请明确本次取值。",
                        "conflicting_fields": conflicts}
            node_inputs = {**{key: _[key] for key in misplaced}, **(node_inputs or {})}
            state.append_transcript("run_node_inputs_normalized", node_type=node_type,
                                    moved_fields=misplaced)

    requested_inputs = json.loads(json.dumps(node_inputs, ensure_ascii=False, default=str))

    if node_type == "experiment":
        fields = deliverable if isinstance(deliverable, dict) else {}
        path, kind = fields.get("path"), fields.get("artifact_type")
        target = path.strip().replace("\\", "/").lstrip("./") if isinstance(path, str) else ""
        work = (node_inputs or {}).get("writing_work")
        if ((node_inputs or {}).get("complete_manuscript") is True
                or isinstance(work, dict) and work.get("scope") == "complete_manuscript"
                or isinstance(kind, str) and canonical_artifact_type(kind.strip()) == "manuscript"
                or target.startswith(("paper/", "writing/"))):
            return {
                "status": "error", "child_started": False,
                "error_code": "experiment_cannot_own_manuscript_deliverable",
                "suggested_owner": "writing",
                "error": "请将最终稿件和论文 PDF 交给 Writing。Experiment 可以核验环境或准备依赖。",
            }

    # This is a host commission. Only the coordinator can request it in the
    # current call. A file, prior child configuration or natural-language task
    # must never make an analysis eligible to authorize drafting.
    manuscript_review = (node_inputs or {}).get("manuscript_review", False)
    if ("manuscript_review" in _ or type(manuscript_review) is not bool
            or (node_type == "analysis" and type((node_inputs or {}).get("reconsider_direction", False)) is not bool)):
        return {"status": "error", "error_code": "invalid_review_request", "child_started": False,
                "error": "Use boolean flags in node_inputs for reconsider_direction or manuscript_review."}
    if "manuscript_review" in (node_inputs or {}):
        node_inputs = dict(node_inputs)
        del node_inputs["manuscript_review"]
    if manuscript_review:
        from core.side_effect_contract import promised_read_only
        if (state.node_type != "_orchestrator" or node_type != "analysis"
                or (requested_input_source["node_inputs"] or {}).get("manuscript_review") is not True
                or read_only or promised_read_only(state) or resume_run_id not in (None, "", "fresh")
                or node_inputs.get("reconsider_direction") or node_inputs.get("project_replan_source")
                or node_inputs.get("mode") or node_inputs.get("edit_target")
                or node_inputs.get("brief_source") == "session_request"):
            return {"status": "error", "error_code": "invalid_review_request", "child_started": False,
                    "error": "Use an explicit node_inputs.manuscript_review=true on a fresh coordinator "
                             "assignment to analysis, without direction, editing or resume options."}
        # Adapt to Analysis's existing independent judgment contract. Its
        # direction choice alone never confers drafting authority.
        node_inputs["reconsider_direction"] = True

    # A user's open research question can be delegated without an invented
    # interpretation of the results. Narrower scientific assignments keep
    # their own question. On recovery the accepted input is already pinned.
    # A bare delegation of an existing human request needs no routing label.
    # Never fill over a scoped scientific, planning or consultation assignment.
    direct_inputs = node_inputs or {}
    original_report = (direct_inputs.get("brief_source") == "session_request"
                       and direct_inputs.get("return_artifact") == "scientific_assessment"
                       and not any(direct_inputs.get(k) for k in ("research_question", "scientific_issue", "research_goal", "goals")))
    original_question = ((direct_inputs.get("reconsider_direction") is True
                          or set(direct_inputs) <= {"material_paths", "artifact_ids"})
                         and not any(direct_inputs.get(k) for k in ("task", "research_question", "scientific_issue", "research_goal", "goals")))
    if (node_type == "analysis" and state.node_type == "_orchestrator"
            and state.hook_state.get("human_intake_ref") and (original_report or original_question)):
        from core.research_intake import session_human_requests
        human_requests = session_human_requests(state)
        if human_requests:
            actual_question = human_requests[-1]
            node_inputs = {**direct_inputs, "task": actual_question["text"]}
            if original_report and not direct_inputs.get("mode") and direct_inputs.get("material_paths"):
                node_inputs["mode"] = "reader_edition"
            state.append_transcript("research_direction_question_from_user", request_index=actual_question["index"],
                                    text_sha256=actual_question["text_sha256"], session_id=state.session_id)

    # Validate a supplied contract before delegation, flow transitions or other
    # dispatch effects. Recovery above resumes the exact recorded child instead
    # of retroactively changing its accepted contract.
    _identity = None
    if task_instance_uuid or task_contract_digest:
        _identity, _identity_error = _resolve_task_identity(
            state, node_type, task_instance_uuid, task_contract_digest)
        if _identity_error:
            return _identity_error

    if node_type == "experiment":
        from core.formal_study import dispatch_inputs
        from core.planned_task_proposal import ProposalPending
        try:
            node_inputs = dispatch_inputs(state, _identity, node_inputs or {}, _)
        except ProposalPending as exc:
            return {"status": "error", "error_code": exc.code, "error": exc.detail,
                    "child_started": False, **exc.facts}

    from shared.lib.study_comparison import bind_comparison, is_comparison
    if is_comparison(state, node_type, node_inputs or {}):
        try:
            node_inputs = {**node_inputs, "study_comparison": bind_comparison(state, node_inputs["study_comparison"])}
        except ValueError as exc:
            return {"status": "error", "error_code": "invalid_study_comparison", "error": str(exc)}

    review_launch = {}
    if state.node_type == "_orchestrator":
        from core import manuscript_evidence
        fresh_assignment = not read_only and not recovering_call
        if node_type == "writing" and (fresh_assignment or manuscript_evidence.enabled(state)):
            node_inputs = node_inputs or {}
            if fresh_assignment:
                from nodes.writing.work_owner import direct_session_assignment
                node_inputs = direct_session_assignment(state, node_inputs, resumed=resume_run_id not in (None, "", "fresh"))
            if hold := manuscript_evidence.before_manuscript(
                    state, node_inputs, resume_run_id=resume_run_id, read_only=read_only):
                return hold
        elif manuscript_review:
            node_inputs, attempts = manuscript_evidence.review_assignment(state, node_inputs)
            if attempts is None:
                return {"status": "error", "error_code": "no_research_review", "child_started": False,
                        "error": "No research review is pending. Use a plain task for an independent consultation."}
            review_launch = {"manuscript_evidence": attempts, "review_protocol": 2}

    if (not recovering_call and _LEGACY_DECISION.get() is None
            and node_type != "_reviewer"
            and resume_run_id in (None, "", "fresh")):
        _redispatch_block = _check_no_redispatch_guard(
            state,
            node_type=node_type,
            node_inputs=node_inputs,
            forward_artifact_ids=forward_artifact_ids,
            task_instance_uuid=task_instance_uuid,
        )
        if _redispatch_block is not None:
            return _redispatch_block

    if (node_type == "writing" and state.node_type == "_orchestrator" and state.project_worktree
            and not read_only and not recovering_call):
        from nodes.writing.author_projects import selected_author
        from core.side_effect_contract import promised_read_only
        if promised_read_only(state) is None:
            selected, selection_error = selected_author(state, node_inputs or {}, resume_run_id, _identity)
            if selection_error:
                return selection_error
            if selected and not resume_run_id:
                # An edit_target can identify a complete author even when the
                # incoming dispatch is scoped to a single change.
                if manuscript_evidence.enabled(state):
                    if hold := manuscript_evidence.before_manuscript(
                            state, node_inputs, resume_run_id=selected):
                        return hold
                state.append_transcript("writing_author_project_resolved", child_run_id=selected)
                resume_run_id = selected

    waiting_author = None
    if node_type == "_reviewer" and not recovering_call:
        from core.side_effect_contract import promised_read_only
        from shared.lib.scientific_assessments import offer_revision_before_review, review_before_author

        node_inputs = dict(node_inputs or {})
        # Only a newly accepted, scoped review can bind its downstream author.
        node_inputs.pop("review_waiting_author", None)
        node_inputs.pop("review_waiting_dispatch_id", None)
        if state.node_type == "_orchestrator" and not read_only and promised_read_only(state) is None:
            sequence = node_inputs.get("review_sequence")
            if sequence == "before_revision":
                if waiting := review_before_author(state, node_inputs):
                    waiting_author = waiting["author"]
                    node_inputs["review_subject"] = waiting["subject"]
            # Reusing the reviewer's context is a new assignment on this user
            # turn. Recovery of an already accepted call returns above.
            elif sequence != "review_only" and not task_instance_uuid:
                if offer := offer_revision_before_review(state, node_inputs):
                    return offer

    # Scientific modality and earlier missing dataset records do not qualify
    # a new dispatch. Actual input consumers report concrete missing inputs.
    _dispatch_deviations: list[dict] = []

    # 委派登记放在**工具入口**：run_node 有多条派发路径（同步 / 后台 / 重试
    # 包装），登记埋在其中任何一条深处都会漏 —— 实测埋在 _execute_with_infra_retry
    # 里，真实路径没走到，守卫照旧把子节点写自己目录的产出回滚。
    # 这里是所有路径的必经点，且早于任何子节点写入。
    background_integration = (background and node_type == "_curator"
                              and state.node_type == "_orchestrator" and state.project_worktree is not None)
    if not background_integration:
        note_delegated_workspace(state, node_type)

    # ── 「不要修改文件」是派发方的结构化声明（#973，wangd 2026-10-21）─────────
    # 用户的原话只在调度器手上，所以由它在派发时声明；框架不去猜那句话的意思。
    # 调度器自己也受这份承诺约束（它有交付写权，能写项目根的文件），承诺从此刻
    # 起到这次请求结束（下一条真实用户消息，见 core.session_driver.run_turn）。
    # 子 run 的那份由 executor 在开工前冻住（父有就继承，见 dispatch_promise）。
    from core.runtime_phase import current as runtime_phase_origin
    if (read_only and str(getattr(state, "node_type", "")) == "_orchestrator"
            and runtime_phase_origin(state) is None):
        from core.side_effect_contract import declare_read_only

        declare_read_only(state, quote=read_only_note, said_by="user",
                          declared_by_run_id=state.run_id)

    # A paused legacy decision carries its original accepted action directly.
    # Merely having an old flow record cannot restrict or claim a new dispatch.
    authorized_flow_entry = _LEGACY_DECISION.get()
    if not any(authorized_flow_entry is entry for entry in
               state.hook_state.get("pending_post_node_flow") or []):
        authorized_flow_entry = None

    from core import callee_policy, task_constraints as _tc

    # Only the host can attest that this dispatch resolved the frozen
    # registration. A caller-provided envelope grants no forwarding rights.
    data_binding = {}
    if (node_type == "data" and state.node_type == "_orchestrator"
            and getattr(state, "project_worktree", None) and resume_run_id in (None, "", "fresh")):
        from shared.lib.data_handoff_contract import bind_coordinator_request
        if bound := bind_coordinator_request(state, node_inputs or {}):
            node_inputs = bound
            data_binding["data_request_sha256"] = bound["handoff_envelope"]["request_sha256"]

    # Monotonically inherit parent task constraints and narrow with any structured
    # declaration supplied on this dispatch (#1338, #1383 Item D).
    parent_tc = _tc.load(state)
    requested_tc = _tc.TaskConstraints()
    _ni_map = node_inputs if isinstance(node_inputs, dict) else {}
    if isinstance(task_constraints, dict):
        requested_tc = _tc.narrow(
            requested_tc,
            _tc.compile_constraints(task_constraints, source="run_node.task_constraints"),
        )
    if isinstance(_ni_map.get("task_constraints"), (dict, list, str)):
        requested_tc = _tc.narrow(
            requested_tc,
            _tc.compile_constraints(_ni_map.get("task_constraints"), source="node_inputs.task_constraints"),
        )
    if isinstance(_ni_map.get("research_goal"), dict) and _ni_map["research_goal"].get("constraints") is not None:
        requested_tc = _tc.narrow(
            requested_tc,
            _tc.compile_constraints(_ni_map["research_goal"]["constraints"], source="research_goal.constraints"),
        )
    child_tc = _tc.narrow(parent_tc, requested_tc)
    if child_tc.is_constrained():
        node_inputs = {**_ni_map, "task_constraints": child_tc.to_dict()}

    # A dispatch narrows this branch only. Parent-wide limits were bound at
    # intake. A wildcard harness still has to honor a specific exclusion.
    parent_callable = callee_policy.effective(state)
    def within_constraints(name):
        return (name not in child_tc.effective_disallowed_callees()
                and (child_tc.allowed_callees is None
                     or _is_allowed_callee(list(child_tc.allowed_callees), name)))

    if not within_constraints(node_type):
        return {
            "status": "error",
            "error_code": "callee_disallowed_by_task_constraints",
            "error": (
                f"当前任务约束禁止调起 {node_type!r}"
                + (f"（原因：{child_tc.reason}）" if child_tc.reason else "")
                + "。请使用当前允许的本地/分析/审阅节点完成核验，不要派发受限节点。"
            ),
            "parent_callable_nodes": parent_callable,
            "task_constraints": child_tc.to_dict(),
        }
    if not _is_allowed_callee(parent_callable, node_type):
        if callee_policy.legacy_migration_blocked(state, node_type):
            return {"status": "error", "error_code": "legacy_callee_authority_unverified",
                    "error": f"旧检查点没有 {node_type!r} 的授权来源。请先核对原派发和交付回执，"
                             "再由当前有效授权接手仍未完成的工作。",
                    "parent_callable_nodes": parent_callable}
        return {"status": "error", "error": f"父节点 callable_nodes 不允许调起 {node_type!r}。",
                "parent_callable_nodes": parent_callable}

    # ── 递归深度 ────────────────────────────────────────────────────────────
    # v1.4: owner_config 可以 per-node override（通过 state.hook_state）
    effective_max_depth = state.hook_state.get("_subagent_max_depth_override", MAX_DEPTH)
    new_depth = state.depth + 1
    if new_depth > effective_max_depth:
        return {
            "status": "error",
            "error": (
                f"递归深度超过上限 {effective_max_depth}（当前 depth={state.depth}）。"
                f"用 HARNESS_FRAMEWORK_MAX_SUBAGENT_DEPTH env 或 owner_config.yaml "
                f"subagent.max_depth 可改，但通常意味着 LLM 在打转 —— 先看父 "
                f"harness rules 是否够严。"
            ),
        }

    # ── harness 存在性预检 ────────────────────────────────────────────────────
    try:
        child_harness = load_harness(node_type)
    except FileNotFoundError as e:
        _hint = ""
        if node_type == "review":
            # v0.4 删了 'review' 节点：同一事实（harness 不存在）只在这一处答，
            # 顺手把别名指路带上，别让模型再猜一次。
            _hint = (
                "\nnode_type='review' 已废弃（v0.4 删）。Manuscript 审稿用 `_reviewer`：\n"
                "  run_node(node_type='_reviewer', node_inputs={'artifact_id': '<manuscript id>', "
                "'source_node_type': 'writing', 'producer_run_id': '<writing 子 run id>'})\n"
                "_reviewer 会自动按 source_node 加载 nodes/<source>/review_spec.md。"
            )
        return {"status": "error", "error": str(e) + _hint}

    deliverable, error = _resolve_deliverable(state, child_harness, deliverable, read_only)
    if error:
        return error

    if background_integration:
        # Only the restricted integration path may run beside a shared workspace
        # owner. Never fall back to a synchronous, write-capable maintenance run.
        from nodes._curator.background import enqueue
        if resume_run_id or read_only or (node_inputs or {}).get("mode", "integration") != "integration":
            return {"status": "skipped", "reason": "background_integration_only"}
        return enqueue(state, (node_inputs or {}).get("artifact_ids") or forward_artifact_ids)

    if background and getattr(state, "project_worktree", None) is not None:
        # Scheduling is owned here. A shared Git lane needs serial execution,
        # not a second model call that reconstructs the very same task inputs.
        background = False
        state.append_transcript("run_node_scheduling_normalized", node_type=node_type,
            requested_background=True, execution="foreground", reason="shared_project_worktree")

    # Input declarations help the child interpret material. Only the absence
    # of a real task is an execution error; unknown field names are preserved.
    task_fields = child_harness.task_input_fields
    if task_fields and not (resume_run_id and resume_run_id != "fresh") and not (isinstance((node_inputs or {}).get("task"), str)
                            and node_inputs["task"].strip()):
        task_values = [(key, (node_inputs or {}).get(key)) for key in task_fields]
        task_values = [(key, value) for key, value in task_values
                       if (isinstance(value, str) and value.strip())
                       or (isinstance(value, (dict, list)) and value)]
        if not task_values:
            return {
                "status": "error", "error_code": "missing_dispatch_task",
                "error": f"{node_type} 缺少本次实际任务；用 task 简述工作，或在 node_inputs 中提供 "
                         f"{' 或 '.join(task_fields)}。",
                "task_input_fields": task_fields,
            }
    if node_type == "_reviewer" and resume_run_id in (None, "", "fresh"):
        from core import project_review_scope

        inputs = node_inputs or {}
        project_review = inputs.get("source_node_type") == "_project" or inputs.get("review_subject") is not None
        focused = (state.node_type == "_orchestrator" and state.project_worktree
                   and not inputs.get("source_node_type") and not inputs.get("producer_run_id"))
        if project_review or focused:
            try:
                binder = project_review_scope.bind if project_review else project_review_scope.bind_focused
                node_inputs = binder(state, inputs, forward_artifact_ids)
            except (ValueError, OSError) as exc:
                return {"status": "error", "error_code": "project_review_subject_unavailable",
                        "error": str(exc), "review_started": False}
            if not state.project_worktree:
                forward_artifact_ids = list(dict.fromkeys([*(forward_artifact_ids or []), node_inputs["artifact_id"]]))
    state.hook_state["_dispatched_any_child"] = True

    # ── 服务节点不许异步（2026-08-04 e2e8 实测）────────────────────────────
    #
    # `post_run_flow: none` 声明的是"我是服务，我的返回值就是调用方要的东西"
    # （见 core/harness.py 的 is_service）。这种调用天生同步 —— 需求方拿不到
    # 货就没法往下做。
    #
    # 实测事故：writing 缺图，正确地派了 postprocess，但传了 background=true。
    # 框架于是回它"已在后台启动……**不要**轮询等待"。它照做了：写了个占位框
    # （placeholder.tex → compile_latex → 装进 figures/），编译，收工。半小时后
    # 真图画好了，稿子早已定稿 —— 交付出去的论文里是 "[Figure placeholder]"。
    #
    # 判决拆除（run_node:1839 降格）：这里曾机械拒绝服务节点 background。二审核出
    # 送达口是存在的（_report_background_done → _inject_to_parent），所以「拿不到货」
    # 不是物理事实，是预测判决。现在放行，但**账要记**：hook_state 里登记一笔
    # `pending_service_results`（服务结果未到不得定稿），结果到货即消
    # （见 _report_background_done）。派发返回值也把这句话带回给调用方。
    _service_pending = bool(background and child_harness.is_service)

    # An explicit resume already restores its exact checkpoint. New tasks can
    # read prior outputs when useful; no latest-node attempt is imposed as a task.

    # ── issue #254/#260：curator integration 的 artifact 必须真搬进去 ────────
    # 实测（jicq 两次独立复现）：orchestrator 起 curator 只在 node_inputs 里传了
    # `artifact_ids`（一串 id 字符串），**没有 forward 实体**。curator 于是只能
    # `read_external_artifact` 跨 run 读——读得到，但 `scan_artifact_disagreements`
    # 只扫本地 `state.list_artifacts()`，永远扫不到它们 → 我 #229 加的整合收据记
    # `artifacts_scanned=[]` → 机械 QC 必挂 → 整合门禁**谁都过不去**。
    #
    # 那是我造的门：把"必须被 scan 扫到"当作整合的机械证据时，没有验证 curator
    # 到底拿不拿得到本地 artifact（#151 同款错误形状）。
    #
    # forward 机制本来就有（`forward_artifact_ids` → executor 会 save_artifact
    # 进子 run，标 `_forwarded_input`，`list_artifacts()` 看得见）——缺的只是
    # 没接到这条路径上。这里机械补齐：**光靠 prompt 指引不够**，模型漏传一次
    # 就又是一轮白跑。caller 显式传了就尊重 caller，没传才自动补。
    if (
        node_type == "_curator"
        and not forward_artifact_ids
        and isinstance(node_inputs, dict)
        and node_inputs.get("mode") in (None, "integration", "mode_1")
    ):
        _target_ids = node_inputs.get("artifact_ids")
        if isinstance(_target_ids, str):
            _target_ids = [_target_ids]
        _target_ids = [str(x) for x in (_target_ids or []) if str(x).strip()]
        if _target_ids:
            forward_artifact_ids = _target_ids
            state.append_transcript(
                "curator_integration_autoforward",
                artifact_ids=_target_ids,
                note="caller 未传 forward_artifact_ids；框架按 node_inputs."
                "artifact_ids 自动 forward，否则 scan 扫不到本地 artifact "
                "（issue #254/#260）",
            )
        # producer_run_id 同样别指望模型传（实测 receipt 里是 null）——账本里
        # 有确定答案：pending_post_node_flow 里按目标 artifact 或 trigger_node
        # 反查产出它的那个 run。（legacy 的 pending_curator_integrations 镜像随
        # curator 退出 flow 一并删除。）
        if not node_inputs.get("producer_run_id"):
            _tgt = set(_target_ids)
            _trigger = node_inputs.get("trigger_node")
            _found = None
            if True:
                for _e in state.hook_state.get("pending_post_node_flow") or []:
                    _ids = {str(x) for x in (_e.get("artifact_ids") or [])}
                    _hit = (_tgt and _ids & _tgt) or (
                        _trigger and _e.get("producing_node") == _trigger
                    )
                    if _hit:
                        _found = _e.get("producing_run_id")
                        break
            if _found:
                node_inputs = {**node_inputs, "producer_run_id": _found}

    # ── 解析 forwarded artifacts ────────────────────────────────────────────
    # 显式 forward_artifact_ids（caller 给了）→ 完全按 caller 传的，不自动补
    # 缺省（caller 没传）→ 框架按 child.required_input_artifact_types 自动从父 state 选
    autoresolved_note: dict | None = None
    selected_input_ids: list[str] | None = None
    upstream_artifacts: list[dict] = []
    _bound = getattr(state, "project_worktree", None) is not None
    if forward_artifact_ids:
        # 显式选择：引用不成形只在这一处判（判决拆除：1994/2020 两份抄件已并入）。
        _ok, missing = _resolve_forward_artifacts(state, forward_artifact_ids)
        if missing:
            return {
                "status": "error",
                "error": _unusable_forward_message(missing),
            }
        selected_input_ids = [str(aid) for aid in forward_artifact_ids]
        if _bound:
            # Project 模式**不搬文件**（子节点直读共享 worktree），但 forward_artifact_ids
            # 是**选择**，必须送达子 run —— 此前这里整个忽略掉（还发
            # artifact_forward_ignored_project_v2 事件、工具描述让 caller "不用费心挑"），
            # 于是同类型多份可见时子节点没有任何机械通道知道用哪份，writing 只好自造
            # `upstream_artifact_inventory` 私有申报格式绕行，其宽容解析器静默丢弃
            # 写错形状的项 → 调度器整晚困在假 ambiguous 里（2026-08-18 实测）。
            # 修法：文件照旧不搬，选择经 executor 落 hook_state 机械送达。
            state.append_transcript(
                "artifact_selection_forwarded_project",
                child_node_type=node_type,
                artifact_ids=selected_input_ids,
            )
            autoresolved_note = {
                "project_workspace": True,
                "selected_input_ids": selected_input_ids,
                "note": (
                    "No files were forwarded. The child reads the shared Session "
                    "worktree directly; forward_artifact_ids was recorded as the "
                    "child's input selection."
                ),
            }
        else:
            # 未绑 Project 的 CLI / fixture run：真正搬运文件。
            upstream_artifacts = _ok
    elif _bound and (node_type != "experiment" or resume_run_id in (None, "", "fresh")):
        # Multiple historical records are context, not a dispatch qualification.
        _auto_ids, _conflict = _canonical_input_selection(
            state, node_type,
            list(child_harness.required_input_artifact_types or []))
        if _conflict is not None:
            _dispatch_deviations.append(_conflict)
            node_inputs = {**(node_inputs or {}), "runtime_input_selection": _conflict}
        if _auto_ids:
            selected_input_ids = list(_auto_ids)
            state.append_transcript(
                "artifact_selection_autoresolved_project",
                child_node_type=node_type,
                artifact_ids=selected_input_ids,
                note="每个必需输入类型都只有一个候选，框架代为选定并送达",
            )
        autoresolved_note = {
            "project_workspace": True,
            "selected_input_ids": selected_input_ids,
            "unresolved_selection": _conflict,
            "note": (
                "No files were forwarded. The child reads upstream node directories "
                "directly from the shared Session worktree."
                + ("" if not selected_input_ids else
                   " Only unique records were selected; ambiguous types remain "
                   "unselected and do not establish scientific support.")
            ),
        }

    if node_type in {"writing", "_reviewer"} and selected_input_ids:
        from shared.lib.scientific_assessments import pin_selected_assessments
        node_inputs = pin_selected_assessments(state, selected_input_ids, node_inputs or {})

    # ── 输出目录：父 state.root 的兄弟（output/<child_run>/）─────────────────
    base_dir = state.root.parent

    _dispatch_id = f"disp_{uuid4().hex}"
    if waiting_author:
        node_inputs.update(review_waiting_author=waiting_author, review_waiting_dispatch_id=_dispatch_id)

    sub_run_id = f"{state.node_type}->{node_type}@d{new_depth}"
    # Recovery selects an exact saved child. New calls never guess an old run.
    _resume_run_id: str | None = None
    restore_assignment = False
    if resume_run_id == "fresh":
        # fresh = 放弃续跑另起一条，不是在旧的还活着时并排再起一条（#1199，#1052 验收 4）。
        # 同任务身份还有执行者的 child 在 → 拒，给出 cancel 出口；不替模型自动 cancel
        # （取消不可逆，要它显式做），也不允许并存记一笔（两个执行者会为同一件事各写一份结果）。
        _live = live_same_task_children(state, node_type, _identity)
        if _live:
            _live_ids = [info["run_id"] for info in _live]
            return {
                "status": "error",
                "error_code": "fresh_target_still_running",
                "error": (
                    f"同一任务还有在跑的 child {_live_ids}（或正停在等人答复）。fresh 不会在它"
                    "还活着时并排再起一个 —— 两个执行者会为同一件事各写一份结果。\n"
                    "要看它到哪了用 runtime_control(action='progress', child_run_id=...)；"
                    "确实要放弃它，先 runtime_control(action='cancel', child_run_id=...) 停掉，"
                    "等它拿到终态（run_end 落盘）再 fresh。"),
                "live_child_run_ids": _live_ids,
            }
        state.append_transcript(
            "run_node_fresh_requested", node_type=node_type)
    elif resume_run_id:
        if (Path(resume_run_id).name != resume_run_id or resume_run_id in (".", "..")
                or not run_in_scope(base_dir / resume_run_id, research_scope(state))):
            return {"status": "error", "error_code": "resume_workspace_mismatch",
                    "error": "The requested run is not available in this research workspace."}
        # 指名的 run 还有执行者 = 它没被打断，续它就是同一个 run 上两个 loop（#1164）。
        if run_has_live_executor(resume_run_id):
            return {
                "status": "error",
                "error_code": "resume_target_still_running",
                "error": (
                    f"run {resume_run_id} 还在跑（或正停在等人答复），不是被打断 —— "
                    "续它会在同一个 run 上再起一个 loop。\n"
                    "要看它到哪了用 runtime_control(action='progress')；要改方向用 "
                    "runtime_control(action='inject')；要停用 runtime_control(action='cancel')。"
                    "确实要另起一个，用 resume_run_id='fresh'。"),
                "requested_resume_run_id": resume_run_id,
            }
        _resume_run_id = resume_run_id
        if _identity or node_type == "experiment":
            from core.delegation_inputs import experiment_resume_inputs, first_dispatch

            directory = base_dir / resume_run_id
            try:
                target, original_ids = first_dispatch(directory)
                if not target or not same_node(target.get("node_type"), node_type):
                    raise ValueError("找不到该节点的原始派发记录")
                mismatch = task_identity_mismatch(target, _identity or {})
                if mismatch:
                    raise ValueError(mismatch)
                if node_type == "experiment" and not _identity:
                    if selected_input_ids is None:
                        selected_input_ids = original_ids
                    node_inputs = experiment_resume_inputs(
                        directory, node_inputs or {}, selected_input_ids
                    )
                    # The original child already holds the selected files. Recopying
                    # today's versions would change an otherwise identical assignment.
                    upstream_artifacts = []
                    restore_assignment = True
            except (OSError, ValueError, TypeError) as exc:
                return {
                    "status": "error", "error_code": "resume_task_identity_mismatch",
                    "child_started": False, "requested_resume_run_id": resume_run_id,
                    "error": (
                        f"无法按原任务续跑 {resume_run_id}（{exc}）。"
                        "继续原任务时保留原合同身份，省略任务正文和输入选择。"
                        "任务或输入已变更时请用 resume_run_id='fresh'，保留原运行和已有成果。"),
                }
    if node_type == "writing" and _resume_run_id:
        from nodes.writing.work_owner import stopped_author_result
        stopped = stopped_author_result(state, _resume_run_id)
        if stopped:
            state.append_transcript("writing_resume_observed_terminal", child_run_id=_resume_run_id,
                                    cause=stopped["cause"], new_child_dispatched=False)
            return {"status": "failed", "child_status": "failed", "child_node_type": node_type,
                    "child_run_id": _resume_run_id, "child_turns": stopped["last_author_turn"],
                    "new_child_dispatched": False, "stopped_author": stopped}

    child_args = dict(
        node_type=node_type,
        project_id=state.project_id,
        node_inputs=node_inputs or {},
        upstream_artifacts=upstream_artifacts,
        selected_input_ids=selected_input_ids,
        depth=new_depth,
        sub_run_id=sub_run_id,
        resume_run_id=_resume_run_id,
        **({"restore_assignment": True} if restore_assignment else {}),
        deliverable=deliverable,
        # 「这个任务允许中途停下作业吗」只能由派发方回答（#1084 第二节）。
        planned_stop_authorized=bool(planned_stop_authorized),
        planned_stop_note=str(planned_stop_note or ""),
        # 「不要修改文件」（#973）：只能由派发方给出；executor 开工前冻住。
        read_only=bool(read_only),
        # 任务与派发身份进 child State 与 run_start（#1080 第 4 条）。
        task_instance_uuid=(_identity or {}).get("task_instance_uuid"),
        task_contract_revision=(_identity or {}).get("task_contract_revision"),
        task_contract_digest=(_identity or {}).get("task_contract_digest"),
        **({"resource_budget": dict(resource_budget)} if isinstance(resource_budget, dict) and resource_budget else {}),
        **({"human_intake_ref": state.hook_state["human_intake_ref"]} if state.hook_state.get("human_intake_ref") else {}),
        **({"research_deadline": state.research_deadline} if getattr(state, "research_deadline", None) else {}),
    )

    # Recheck the actual inputs after resolving task aliases, input files and
    # implicit author resumes. The raw model request need not spell them out.
    if research_isolation.active(state) and research_isolation.blocked(
            state, "run_node", dict(child_args, task_id=task_id)):
        return _deferred_child()

    from core import continuous_research
    from core.coordinator_turn import identity
    replan = continuous_research.dispatch_stage(state) if state.node_type == "_orchestrator" else None
    owner = None
    if (state.node_type == "_orchestrator" and state.hook_state.get("continuous_loop")
            and continuous_research.enabled(state) and not _resume_run_id and authorized_flow_entry is None):
        owner = identity(state)
        if existing := _active_background(state, owner, replan, task_id, child_args):
            return existing

    if authorized_flow_entry is not None:
        authorized_flow_entry["action_prior_state"] = authorized_flow_entry.get("decision_state")
        authorized_flow_entry[_ACTION_TARGET_KEY] = node_type
        authorized_flow_entry["decision_state"] = "action_in_progress"
        authorized_flow_entry["action_attempt_count"] = int(authorized_flow_entry.get("action_attempt_count") or 0) + 1
        authorized_flow_entry["action_started_at"] = datetime.now(UTC).isoformat()
        state.append_transcript("decision_action_started",
            producing_run_id=authorized_flow_entry.get("producing_run_id"),
            authorized_action=authorized_flow_entry.get("authorized_action"),
            authorized_target_node=node_type,
            prior_state=authorized_flow_entry["action_prior_state"],
            action_attempt_count=authorized_flow_entry["action_attempt_count"])

    if authorized_flow_entry is not None:
        authorized_flow_entry["action_dispatch_id"] = _dispatch_id

    state.append_transcript(
        "subagent_call_start",
        child_node_type=node_type,
        child_depth=new_depth,
        background=background,
        forwarded_artifacts=[a["type"] + ":" + a["name"] for a in upstream_artifacts],
        autoresolved=autoresolved_note,
        node_inputs_preview=str(node_inputs or {})[:300],
        **data_binding,
        # 这次派发的身份（#1080 第 4 条）。子 run 的 `parent_dispatch_id` 就是它
        # —— 审计据此把「父这边的哪一次调用」和「子那边的哪一个 run」接上。
        dispatch_id=_dispatch_id,
        parent_tool_call_id=state.hook_state.get("_current_tool_call_id_being_executed"),
        task_instance_uuid=(_identity or {}).get("task_instance_uuid"),
        task_contract_revision=(_identity or {}).get("task_contract_revision"),
        task_contract_digest=(_identity or {}).get("task_contract_digest"),
    )

    # Dispatch is a runtime fact, not model-authored speech. Task inputs stay in
    # the child request/checkpoint; readers render status from these identities.
    # Emit only after validation, so rejected requests never promise execution.
    state.append_transcript(
        "node_dispatched", node_type=node_type, dispatch_id=_dispatch_id,
        background=bool(background),
    )

    exec_kwargs = dict(child_args, state_dir=base_dir, parent_state=state,
                       llm=LLMClient(), parent_dispatch_id=_dispatch_id)

    # #143 gap 3：绑定的 task 随 run 一起进 in_progress（best-effort）。
    _task_start_best_effort(state, task_id, node_type)

    from core import child_dispatch

    # A late result or review belongs to the instructions at launch. Keep its
    # identity on the native dispatch, outside all model-supplied inputs.
    study_goal_digest = None
    if state.node_type == "_orchestrator" and (
            node_type in {"_reviewer", "writing", "analysis"} or
            (node_type in {"literature", "experiment", "observation", "derivation"}
             and continuous_research.enabled(state)) or
            (node_type == "experiment" and not (node_inputs or {}).get("study_comparison"))):
        from core.study_feedback import available_goal_digest
        study_goal_digest = available_goal_digest(state)
        from core.research_target import binding
        review_launch["research_target_binding"] = binding(state)

    child_dispatch.prepare(state, {
        "dispatch_id": _dispatch_id,
        "node_type": node_type,
        **({"replan_stage": replan} if replan else {}),
        **({"study_goal_digest": study_goal_digest} if study_goal_digest else {}),
        **({"issue_review_epoch": state.hook_state.get("_issue_review_epoch", 0)}
           if node_type == "analysis" and continuous_research.enabled(state) else {}),
        **review_launch,
        **({"assessment_subject": assessment_subject} if assessment_subject is not None else {}),
        "execution": dict(child_args, parent_dispatch_id=_dispatch_id),
        **({"background_owner": owner} if owner and background else {}),
        "task_id": task_id,
        "autoresolved_note": autoresolved_note,
        "dispatch_deviations": _dispatch_deviations,
        "background": background,
        "owner_tool": "run_node",
        "slot": _.get("_call_slot"),
        "requested_inputs": requested_inputs,
        "requested_input_source": requested_input_source,
    })
    if assessment_subject is not None:
        launch = (child_dispatch.checkpoint(state) or {}).get("child_dispatches", {}).get(_dispatch_id)
        if not launch or launch.get("assessment_subject") != assessment_subject:
            raise ValueError("The selected assessment has no durable child dispatch")

    if node_type == "writing" and _resume_run_id and state.node_type == "_orchestrator" and not read_only:
        from shared.lib.scientific_assessments import record_author_revision_dispatch
        record_author_revision_dispatch(state, _resume_run_id, node_inputs, _dispatch_id)

    # An optional sibling belongs to the coordinator, never the researcher's
    # task or its recovery journal. Both dispatches obey the same authority.
    curation = None
    if (getattr(state, "background_curation", False) is True and state.node_type == "_orchestrator"
            and node_type != "_curator" and not read_only and within_constraints("_curator")
            and _is_allowed_callee(parent_callable, "_curator")):
        from nodes._curator.background import enqueue
        if curate_artifact_ids is None and not node_type.startswith("_"):
            curate_artifact_ids = selected_for_handoff
        if curate_artifact_ids:
            curation = enqueue(state, curate_artifact_ids)

    # ── background 模式：进程内后台跑，立即返回（R1 异步基座 v1）────────────
    if background:
        from core.cancellation import execution_for

        execution_for(state).create_task(
            _run_child_background(
                state,
                node_type,
                node_inputs,
                child_harness,
                autoresolved_note,
                exec_kwargs,
                task_id,
            ), name=f"child-dispatch:{_dispatch_id}",
        )
        _bg_out: dict = {
            "status": "started_background",
            "child_node_type": node_type,
            "note": (
                f"{node_type} 已在后台启动。完成/暂停/失败会自动通知你和用户；"
                "在那之前正常继续对话即可，**不要**轮询等待，也不要重复起同一个节点。"
            ),
        }
        if _service_pending:
            _pending = {
                "node_type": node_type,
                "dispatch_id": _dispatch_id,
                "sub_run_id": sub_run_id,
                "requested_by_run_id": state.run_id,
                "started_at": datetime.now(UTC).isoformat(),
            }
            state.hook_state.setdefault("pending_service_results", []).append(_pending)
            state.append_transcript("service_result_pending", **_pending)
            _bg_out["service_result_pending"] = _pending
            _bg_out["note"] += (
                f"\n⚠️ {node_type} 是**服务节点**（post_run_flow: none）—— 它的返回值就是"
                "你要的东西。这笔账已登记（pending_service_results）：**服务结果未到不得"
                "定稿**（不许用占位符顶替它的产出）；结果到货会作为系统消息回报并销账。"
            )
        if _dispatch_deviations:
            _bg_out["dispatch_deviations"] = _dispatch_deviations
        return _bg_out

    result = await _run_child_dispatch(
        state, node_type, node_inputs, child_harness, autoresolved_note,
        exec_kwargs, task_id, _dispatch_id, _dispatch_deviations,
    )
    if curation:
        result["curation"] = curation
    return result


def _deferred_child():
    return {"status": "deferred", "executed": False, "child_started": False,
            "reason": "unconfirmed_tool_outcome",
            "note": "未派发。先核对原动作的结果，或开展不依赖该动作的研究。"}


def _unknown_child(state, node_type, dispatch_id, *, run_id=None):
    """A suspended child retains its original ownership, including across restarts."""
    from core import child_dispatch
    record = getattr(state, "_child_dispatches", {}).get(dispatch_id) or {}
    if record and not record.get("background") and not record.get("unconfirmed"):
        child_dispatch.mark_unconfirmed(state, dispatch_id)
    return {"status": "interrupted", "child_status": "interrupted", "child_node_type": node_type,
            "dispatch_id": dispatch_id, "child_run_id": run_id or record.get("child_run_id"),
            "outcome": "unknown", "do_not_resubmit": True,
            "note": "该子任务的操作结果尚未确认，请核查原派单，避免重复提交。"}


def _unknown_effect(receipt):
    return (isinstance(receipt, dict) and receipt.get("do_not_resubmit") and not receipt.get("local_continuation_cancelled")
            and (receipt.get("outcome") == "unknown" or receipt.get("physical_outcome") == "unconfirmed"))


async def _run_child_dispatch(state, node_type, node_inputs, child_harness,
                              autoresolved_note, exec_kwargs, task_id, dispatch_id,
                              dispatch_deviations=None, *, summary=None):
    """Normal execution and recovery share execution, pause and parent bookkeeping."""
    from shared.lib.study_comparison import is_comparison

    formal = node_type == "experiment" and (node_inputs or {}).get("formal_test")
    if formal or (is_comparison(state, node_type, node_inputs or {}) and state.project_root):
        from core.planned_task_proposal import ProposalPending
        from core.study_feedback import reserve_dispatch
        try:
            prior = reserve_dispatch(state, exec_kwargs, dispatch_id,
                                     diagnostic=None if formal else node_inputs["study_comparison"])
            if prior is not None and summary is None:
                if state.node_type == "_orchestrator":
                    state.hook_state["_study_returned"] = True
                return {"status": "success" if prior["child_status"] == "completed" else prior["child_status"],
                        "child_status": prior["child_status"], "child_run_id": prior["child_run_id"],
                        "child_node_type": node_type, "study_comparison_result": prior,
                        "recovered": True, "new_child_dispatched": False}
        except ProposalPending as exc:
            return {"status": "error", "error_code": exc.code, "error": exc.detail,
                    "child_started": False, **exc.facts}
    try:
        if summary is None:
            summary = await _execute_with_infra_retry(state, node_type, exec_kwargs)
    except UnconfirmedToolOutcome:
        if research_isolation.active(state):
            return _unknown_child(state, node_type, dispatch_id, run_id=exec_kwargs.get("resume_run_id"))
        raise  # Preserve the accepted legacy dispatch; uncertainty is not failure.
    except Exception as exc:
        if _LEGACY_DECISION.get() is not None:
            _reset_authorized_action(state, node_type, dispatch_id=dispatch_id,
                                     reason=f"{type(exc).__name__}: {exc}")
        raise

    if research_isolation.active(state) and _unknown_effect(summary):
        return _unknown_child(state, node_type, dispatch_id, run_id=summary.get("run_id"))

    # ── 子 run pause → 把 pause 沿着 run_node 工具结果**冒泡**给父 loop ───
    # 父 agent_loop 检测到本工具返回 status="pause" 也会跟着 unwind。
    if summary.get("status") == "paused":
        # 给 paused 子 run 补上 parent_tool_call_id —— chat.py cascade resume 用
        from core.pause import get_paused_run

        child_ctx = get_paused_run(summary.get("paused_run_id") or summary["run_id"])
        if child_ctx is not None:
            # 父 agent_loop 还没把 tool_call_id 暴露给我；用 state.hook_state 临时存
            child_ctx.parent_tool_call_id = state.hook_state.get(
                "_current_tool_call_id_being_executed"
            )
        state.append_transcript(
            "subagent_call_paused",
            child_node_type=node_type,
            child_run_id=summary["run_id"],
            pause_question=(summary.get("pause_event") or {}).get("question", "")[:200],
            # 与 `subagent_call_start` 同一个派发身份（#1052）：平台按它把这次 pause
            # 链回**这一次**派发，而不是「同类型的某一次」。
            dispatch_id=dispatch_id,
        )
        return {
            "status": "pause",
            "pause_event": summary.get("pause_event") or {},
            "child_run_id": summary["run_id"],
            "child_node_type": node_type,
            "note": "child run paused for human input; will resume after answer",
        }

    out = _finish_child(
        state, node_type, node_inputs, summary, child_harness, autoresolved_note, task_id=task_id,
        dispatch_id=dispatch_id,
    )

    # Return the actual child result. Review is an explicit normal node call,
    # never a hidden continuation or a permit for the next dispatch.
    result = out
    if dispatch_deviations and isinstance(result, dict):
        result = {**result, "dispatch_deviations": dispatch_deviations}
    return result


async def _run_child_background(
    parent_state: State, node_type: str, node_inputs, child_harness,
    autoresolved_note, exec_kwargs, task_id=None, *, recovery=None,
) -> None:
    """One background result/error boundary, including after a worker restart."""
    try:
        if recovery is not None:
            out = await _resume_child_dispatch(parent_state, recovery)
        else:
            out = await _run_child_dispatch(
                parent_state, node_type, node_inputs, child_harness, autoresolved_note,
                exec_kwargs, task_id, exec_kwargs.get("parent_dispatch_id"),
            )
    except Exception as e:
        if isinstance(e, UnconfirmedToolOutcome):
            _hold_background(parent_state, exec_kwargs.get("parent_dispatch_id"))
            return
        _reset_authorized_action(
            parent_state,
            node_type,
            reason=f"background {type(e).__name__}: {e}",
            dispatch_id=exec_kwargs.get("parent_dispatch_id"),
        )
        # #143 gap 3：后台崩溃也机械 block 绑定 task（否则永久卡 in_progress）。
        _task_block_best_effort(
            parent_state, task_id, f"后台 {node_type} 崩溃：{type(e).__name__}: {e}"
        )
        _inject_to_parent(
            parent_state,
            f"[后台子节点回报] {node_type} 后台运行崩溃：{type(e).__name__}: {e}。"
            "需要的话检查 runs 目录下的 transcript 或重跑。",
            "background_child",
        )
        _notify_child_event(
            {"kind": "failed", "node_type": node_type, "error": f"{type(e).__name__}: {e}"}
        )
        return

    if research_isolation.active(parent_state) and _unknown_effect(out):
        _hold_background(parent_state, exec_kwargs.get("parent_dispatch_id"))
        return

    summary = {"run_id": out.get("child_run_id"), "status": out.get("child_status"),
               "turns": out.get("child_turns"), "pause_event": out.get("pause_event")}
    if out.get("status") == "pause":
        summary["status"] = "paused"
        # 后台 child 等人工输入：登记续跑上下文，提示用 /answer 答复
        run_id = summary.get("run_id", "?")
        question = (summary.get("pause_event") or {}).get("question", "")
        _BG_PAUSED_CONTINUATIONS[run_id] = {
            "parent_state": parent_state,
            "dispatch_id": exec_kwargs.get("parent_dispatch_id"),
            "node_type": node_type,
            "node_inputs": node_inputs,
            "child_harness": child_harness,
            "autoresolved_note": autoresolved_note,
            "task_id": task_id,
        }
        _inject_to_parent(
            parent_state,
            f"[后台子节点回报] {node_type}[{run_id}] 暂停等人工输入："
            f"{question[:300]} —— 用户用 /answer <答复> 直接回给它。",
            "background_child",
        )
        _notify_child_event(
            {"kind": "paused", "node_type": node_type, "run_id": run_id, "question": question}
        )
        return

    _report_background_done(parent_state, node_type, summary, out,
                            dispatch_id=exec_kwargs.get("parent_dispatch_id"))


def _hold_background(parent_state, dispatch_id):
    from core import child_dispatch
    if not research_isolation.active(parent_state):
        child_dispatch.mark_unconfirmed(parent_state, dispatch_id)
        _inject_to_parent(parent_state, "原后台任务的动作结果尚未确认；框架保留原任务，允许只读核查。",
                          "background_child")
        return
    if not (getattr(parent_state, "_child_dispatches", {}).get(dispatch_id) or {}).get("unconfirmed"):
        _inject_to_parent(parent_state, f"后台派单 {dispatch_id} 的动作结果尚未确认，保留原任务核查，不要重复提交。",
                          "background_child")
    child_dispatch.mark_unconfirmed(parent_state, dispatch_id)


def _report_background_done(parent_state: State, node_type: str, summary: dict, out: dict, *,
                            dispatch_id: str | None = None) -> None:
    from core import child_dispatch
    run_id = summary.get("run_id", "?")
    status = summary.get("status", "?")
    # 服务结果到货即销账（与 run_node 里的 service_result_pending 成对）。
    _pending = parent_state.hook_state.get("pending_service_results")
    if isinstance(_pending, list):
        # Independent assignments may be using the same service at the same time.
        _left = [e for e in _pending if not (isinstance(e, dict) and e.get("node_type") == node_type
                                            and e.get("dispatch_id") in (None, dispatch_id))]
        if len(_left) != len(_pending):
            parent_state.hook_state["pending_service_results"] = _left
            parent_state.append_transcript(
                "service_result_delivered", node_type=node_type, run_id=run_id, status=status)
    imported_ids = [
        a.get("id") for a in (out.get("imported_artifacts") or []) if isinstance(a, dict)
    ]
    _outcome_summary_tail = ""
    outcome = out.get("node_task_outcome")
    findings = outcome.get("findings") if isinstance(outcome, dict) else None
    if findings or out.get("redispatch_required") is False or out.get("dispatch_feedback"):
        _bg_receipt = {
            k: out[k]
            for k in ("dispatch_action", "redispatch_required", "artifact_id", "dispatch_feedback", "resume_contract")
            if k in out and out[k] not in (None, "", [])
        }
        if isinstance(outcome, dict):
            _bg_receipt = {"outcome": outcome.get("outcome"),
                           **({"findings": findings} if findings else {}), **_bg_receipt}
        receipt_text = json.dumps(_bg_receipt, ensure_ascii=False, default=str)
        if findings and len(receipt_text) > 4000:
            # Keep the counts and locator intact even with long corrective feedback.
            brief = {k: v for k, v in findings.items()
                     if k in ("version", "counts", "detail_ref", "detail_error")}
            receipt_text = json.dumps({"outcome": outcome.get("outcome"), "findings": brief,
                                       "incomplete_handoff": True}, ensure_ascii=False)
        _outcome_summary_tail = "\n[节点结构化回执] " + receipt_text[:4000]
    _inject_to_parent(
        parent_state,
        f"[后台子节点回报] {node_type}[{run_id}] 已结束，status={status}，"
        f"turns={summary.get('turns')}，回填 artifact={imported_ids or '无'}。"
        "按真实产物、未完成项及问题决定后续工作；独立审读按需明确调用。"
        f"_curator 仅按需调用，不要重复已有审查。"
        f"向用户汇报结果时引用真实产出，不要凭记忆编。"
        # 只读派发的三类改动（#973）—— 后台跑完也要交到调度器手上，与前台同一句。
        + (f"\n{out['side_effect_note']}" if out.get("side_effect_note") else "")
        + _outcome_summary_tail
        + ("\n[计划任务 proposal] " + json.dumps(out["task_proposals"], ensure_ascii=False)
           if isinstance(out.get("task_proposals"), dict) else ""),
        "background_child",
    )
    # Persist the receipt and updated service list with the handle release.
    child_dispatch.release_background(parent_state, summary.get("run_id"), dispatch_id=dispatch_id)
    _notify_child_event(
        {
            "kind": "completed",
            "node_type": node_type,
            "run_id": run_id,
            "status": status,
            "turns": summary.get("turns"),
            "imported": imported_ids,
            # #1097 第 4 条：后台回报至少要留住 status + effect 摘要，否则
            # "后台跑的"和"前台跑的"在父侧是两种语义。
            "child_obligation_effect": summary.get("child_obligation_effect"),
            "node_task_outcome": out.get("node_task_outcome", summary.get("node_task_outcome")),
            "dispatch_feedback": out.get("dispatch_feedback"),
            "redispatch_required": out.get("redispatch_required"),
            "task_proposals": summary.get("task_proposals"),
        }
    )


def isolate_paused_background(ctx, *, continuation=None) -> bool:
    """Return a consumed question to its background owner without completing the work."""
    from core.pause import unregister_active
    cont = continuation or _BG_PAUSED_CONTINUATIONS.get(ctx.run_id)
    if not cont or not research_isolation.active(cont["parent_state"]):
        return False
    _hold_background(cont["parent_state"], cont.get("dispatch_id") or ctx.state.parent_dispatch_id)
    _BG_PAUSED_CONTINUATIONS.pop(ctx.run_id, None)
    unregister_active(ctx.run_id, status="interrupted")
    return True


async def resume_background_paused(ctx, answer: str) -> None:
    """chat.py /answer 入口：resume 一个 pause 中的后台 child 并走完收尾。

    ctx: core.pause.PausedRunContext（get_deepest_paused() 拿到的）。
    """
    from core.agent_loop import resume_loop
    from core.executor import finalize_run

    run_id = ctx.run_id
    cont = _BG_PAUSED_CONTINUATIONS.pop(run_id, None)
    try:
        result = await resume_loop(ctx, answer)
    except Exception as e:
        if isinstance(e, UnconfirmedToolOutcome) and isolate_paused_background(ctx, continuation=cont):
            return
        _notify_child_event(
            {
                "kind": "failed",
                "node_type": ctx.state.node_type,
                "run_id": run_id,
                "error": f"resume 失败 {type(e).__name__}: {e}",
            }
        )
        return

    if result.status == "paused":
        # 又一次 pause → 保留续跑上下文，等下一个 /answer
        if cont:
            _BG_PAUSED_CONTINUATIONS[run_id] = cont
        q = result.pause_event.question if result.pause_event else ""
        _notify_child_event(
            {"kind": "paused", "node_type": ctx.state.node_type, "run_id": run_id, "question": q}
        )
        if cont:
            _inject_to_parent(
                cont["parent_state"],
                f"[后台子节点回报] {ctx.state.node_type}[{run_id}] 回答后又一次"
                f"暂停等输入：{q[:300]} —— 用户继续用 /answer 答复。",
                "background_child",
            )
        return

    try:
        summary = await finalize_run(ctx.state, ctx.harness, result, ctx.llm, depth=ctx.state.depth)
    except UnconfirmedToolOutcome:
        if isolate_paused_background(ctx, continuation=cont):
            return
        raise
    if cont:
        out = _finish_child(
            cont["parent_state"],
            cont["node_type"],
            cont["node_inputs"],
            summary,
            cont["child_harness"],
            cont["autoresolved_note"],
            task_id=cont.get("task_id"),
            dispatch_id=ctx.state.parent_dispatch_id,
        )
        _report_background_done(cont["parent_state"], cont["node_type"], summary, out,
                                dispatch_id=ctx.state.parent_dispatch_id)
    else:
        _notify_child_event(
            {
                "kind": "completed",
                "node_type": ctx.state.node_type,
                "run_id": run_id,
                "status": summary.get("status"),
                "turns": summary.get("turns"),
                "imported": [],
            }
        )


def finish_background_continuation(run_id: str, summary: dict, *, continuation=None) -> bool:
    """One terminal bookkeeping path for answered and revoked background offers."""
    cont = continuation or _BG_PAUSED_CONTINUATIONS.pop(run_id, None)
    if cont is None:
        return False
    out = _finish_child(
        cont["parent_state"], cont["node_type"], cont["node_inputs"], summary,
        cont["child_harness"], cont["autoresolved_note"], task_id=cont.get("task_id"),
        dispatch_id=cont.get("dispatch_id") or summary.get("parent_dispatch_id"),
    )
    _report_background_done(cont["parent_state"], cont["node_type"], summary, out,
                            dispatch_id=cont.get("dispatch_id") or summary.get("parent_dispatch_id"))
    return True


# ── curator 整合门禁的机械判据（issue #229）─────────────────────────────────
#
# 门禁凭据必须是"目标 artifact 真被整合过"，不是"curator 子 run 返回了"。
# receipt 由 nodes/_curator/hooks.py 在 run 结束机械生成（扫工具调用记录：目标
# 是否成功读取 + 是否被 scan_artifact_disagreements 真正扫到），这里只负责读它
# 并决定放不放行 —— 判定与模型自述无关。


def _curator_receipt_from_child(summary: dict) -> dict | None:
    """从 curator 子 run 的 transcript 读最新一条 integration receipt。"""
    state_dir = summary.get("state_dir")
    if not state_dir:
        return None
    p = Path(state_dir) / "transcript.jsonl"
    if not p.exists():
        return None
    latest = None
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("event") == "curator_integration_receipt":
                latest = e
    except OSError:
        return None
    return latest


def _curator_integration_verdict(summary: dict, ni: dict) -> tuple[bool, str, dict]:
    """(放行?, 不放行的原因, receipt)。

    放行条件（缺一不可）：
      1. 子 run status == completed；
      2. 有 receipt（hook 跑过 —— 没有就是审计缺失，fail-closed）；
      3. receipt.n_unintegrated == 0（每个目标都读到且扫到）。
    合法 no-op（扫全后零候选）照常放行 —— 卡的是"没扫"，不是"没写"。
    """
    receipt = _curator_receipt_from_child(summary) or {}
    status = summary.get("status")
    if status != "completed":
        return False, (f"curator 子 run status={status!r}（非 completed），整合未完成。"), receipt
    if not receipt:
        return (
            False,
            (
                "curator 子 run 没有 integration receipt 事件（"
                "curator_integration_receipt hook 未跑）—— 审计缺失，fail-closed。"
            ),
            receipt,
        )
    if not receipt.get("applicable", True):
        return True, "", receipt  # 非 integration 模式，不该走到这里
    n_un = int(receipt.get("n_unintegrated") or 0)
    if n_un > 0:
        return False, (receipt.get("reason") or f"{n_un} 个目标 artifact 未完成读取+扫描"), receipt
    return True, "", receipt


def _human_intake_digest(state: State) -> str:
    ref = state.hook_state.get("human_intake_ref")
    if not ref:
        return ""
    return hashlib.sha256(
        json.dumps(ref, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _artifact_snapshot(state: State, artifact_id: str | None) -> tuple[Any, Any]:
    if not artifact_id:
        return None, None
    try:
        rec = state.read_artifact(str(artifact_id))
    except Exception:
        return None, None
    if not isinstance(rec, dict):
        return None, None
    return rec.get("version"), rec.get("content_hash")


def _record_no_redispatch_receipt(
    state: State,
    node_type: str,
    summary: dict,
    *,
    autoresolved_note: dict | None = None,
) -> None:
    outcome = summary.get("node_task_outcome")
    if not isinstance(outcome, dict) or outcome.get("redispatch_required") is not False:
        return
    artifact_id = outcome.get("artifact_id")
    version, content_hash = _artifact_snapshot(state, artifact_id)
    selected_ids = sorted(
        str(x)
        for x in ((autoresolved_note or {}).get("selected_input_ids") or [])
        if str(x).strip()
    )
    dispatch_contract = summary.get("dispatch_contract") if isinstance(summary.get("dispatch_contract"), dict) else {}
    receipt = {
        "node_type": canonical_node_type(node_type),
        "child_run_id": summary.get("run_id"),
        "outcome": outcome.get("outcome"),
        "dispatch_action": outcome.get("dispatch_action"),
        "redispatch_required": False,
        "artifact_id": artifact_id,
        "artifact_version": version,
        "artifact_content_hash": content_hash,
        "dispatch_feedback": outcome.get("dispatch_feedback"),
        "detail": outcome.get("detail"),
        "resume_contract": outcome.get("resume_contract"),
        "retry_target": outcome.get("retry_target"),
        "human_intake_digest": _human_intake_digest(state),
        "forward_artifact_ids": selected_ids,
        "task_instance_uuid": dispatch_contract.get("task_instance_uuid"),
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    receipts = [
        item
        for item in (state.hook_state.get("_no_redispatch_receipts") or [])
        if isinstance(item, dict)
        and not (
            item.get("node_type") == receipt["node_type"]
            and item.get("child_run_id") == receipt["child_run_id"]
        )
    ]
    receipts.append(receipt)
    state.hook_state["_no_redispatch_receipts"] = receipts[-32:]


# Only the recorded intake and artifact snapshot establish a change of
# authority or content. A proposed revision and the scheduler's own rationale
# are not independent evidence against a verified delivery.
_NEW_BASIS_INPUT_KEYS = frozenset({
    "review_feedback",
    "scientific_assessment_refs",
    "project_replan_decision",
    "project_replan_source",
    "defect_evidence",
    "new_evidence",
})


def _check_no_redispatch_guard(
    state: State,
    *,
    node_type: str,
    node_inputs: dict | None,
    forward_artifact_ids: list[str] | None,
    task_instance_uuid: str | None,
) -> dict | None:
    """Enforce #1382: after a child returns redispatch_required=False with
    reuse_delivery, repeating the same node without a new user turn, artifact
    change, new forwarded inputs, or structured review/evidence basis is blocked.
    """
    if state.node_type not in {"_orchestrator", "orchestrator"}:
        return None
    canonical = canonical_node_type(node_type)
    receipts = [
        item
        for item in (state.hook_state.get("_no_redispatch_receipts") or [])
        if isinstance(item, dict)
        and item.get("node_type") == canonical
        and item.get("redispatch_required") is False
        and item.get("dispatch_action") == "reuse_delivery"
    ]
    if not receipts:
        return None
    latest = receipts[-1]
    if _human_intake_digest(state) != (latest.get("human_intake_digest") or ""):
        return None
    if task_instance_uuid and task_instance_uuid != latest.get("task_instance_uuid"):
        return None
    inputs = node_inputs if isinstance(node_inputs, dict) else {}
    for key in _NEW_BASIS_INPUT_KEYS:
        value = inputs.get(key)
        if (isinstance(value, (dict, list)) and value) or (
            isinstance(value, str) and value.strip()
        ):
            return None
    if forward_artifact_ids:
        requested_fwd = sorted(str(x) for x in forward_artifact_ids if str(x).strip())
        if requested_fwd != list(latest.get("forward_artifact_ids") or []):
            return None
    artifact_id = latest.get("artifact_id")
    if artifact_id:
        cur_ver, cur_hash = _artifact_snapshot(state, artifact_id)
        if (cur_ver, cur_hash) != (latest.get("artifact_version"), latest.get("artifact_content_hash")):
            return None
    state.append_transcript(
        "run_node_redispatch_blocked_by_receipt",
        node_type=canonical,
        prior_child_run_id=latest.get("child_run_id"),
        dispatch_action=latest.get("dispatch_action"),
        artifact_id=artifact_id,
    )
    return {
        "status": "error",
        "error_code": "redispatch_blocked_by_child_receipt",
        "new_child_started": False,
        "existing_receipt": latest,
        "error": (
            f"上一轮 {canonical}[{latest.get('child_run_id')}] 已返回结构化回执"
            "（dispatch_action='reuse_delivery', redispatch_required=false），"
            "且当前没有新的真实用户修订、受审产物版本变化、新增 forward_artifact_ids "
            "或结构化 review_feedback/新缺陷证据。本次未启动新子节点。"
            "请依据 existing_receipt 与原始用户要求更新判断，不要因调度偏好重复重派；"
            "确有新证据或新缺陷时，请通过 review_feedback 或变更后的产物再发起复核/派发。"
        ),
    }


def _finish_child(
    state: State,
    node_type: str,
    node_inputs,
    summary: dict,
    child_harness,
    autoresolved_note: dict | None,
    task_id: str | None = None,
    dispatch_id: str | None = None,
) -> dict:
    """子 run 结束后的共享 bookkeeping（前台 run_node 与后台包装共用）：
    回填真实产物、保留结果与问题；仅恢复已存在的显式旧决策状态。
    新 run 不登记审读/人工通行流程。

    `dispatch_id`：这个子 run 是哪一次 run_node 调用派出去的（= 子 State 的
    `parent_dispatch_id`），写进 `subagent_call_end`（#1052）。"""
    # ── 回填实际可读产物：从子 run dir 复制到父 ─────────────────────────
    from core import child_dispatch
    saved_result = child_dispatch.finished(state, dispatch_id)
    if saved_result is not None:
        return saved_result
    # All return paths (foreground, resumed and background) use the same
    # launch record. A direct call with no host checkpoint cannot grant follow-up.
    study_goal_digest = None
    launch = {}
    if (state.node_type == "_orchestrator" and dispatch_id and
            node_type in {"analysis", "writing", "_reviewer", "literature", "derivation", "experiment", "observation"}):
        records = (child_dispatch.checkpoint(state) or {}).get("child_dispatches", {})
        launch = records.get(dispatch_id) or {}
        study_goal_digest = launch.get("study_goal_digest")

    imported = (
        []
        if getattr(state, "project_worktree", None) is not None
        else _import_required_outputs(state, summary, child_harness)
    )

    observed_files = []
    if node_type == "writing" and summary.get("state_dir"):
        from core.closing_manifest import observed_run_files
        try:
            observed_files = observed_run_files(Path(summary["state_dir"]),
                Path(state.project_worktree) if getattr(state, "project_worktree", None) else None)
        except (OSError, ValueError, TypeError):
            pass  # An output observation cannot suppress the existing child result.

    # "这次子 run 算不算真的交付了东西" —— 这个判据在下面 flow 登记处也要用。
    # 它必须**只有一个定义**：v1 看 imported artifact，v2 看写进 Git 节点目录的
    # 路径。此前这里用裸 `imported`、下面用 `_delivered`，于是 v2 下
    # （imported 恒为 []）被授权的返修/顺延永远关不掉，flow 卡死。
    # 同一个事实推导两遍，两遍就会不一致 —— 这已经是今晚第三次了。
    _delivered = bool(imported or observed_files) or bool(
        (summary.get("project_workspace") or {}).get("paths")
    )

    # A resumed legacy action closes only its exact recorded dispatch.
    # It does not create a replacement review or an approval obligation.
    authorized_predecessor = next((entry for entry in
        state.hook_state.get("pending_post_node_flow") or []
        if entry.get("decision_state") == "action_in_progress"
        and entry.get("action_dispatch_id") and entry.get("action_dispatch_id") == dispatch_id), None)
    if authorized_predecessor is not None:
        if summary.get("status") == "completed" and _delivered:
            old_run_id = authorized_predecessor.get("producing_run_id")
            state.hook_state["pending_post_node_flow"] = [
                entry
                for entry in (state.hook_state.get("pending_post_node_flow") or [])
                if entry is not authorized_predecessor
            ]
            state.append_transcript(
                "decision_action_completed",
                producing_run_id=old_run_id,
                authorized_action=authorized_predecessor.get("authorized_action"),
                authorized_target_node=node_type,
                replacement_run_id=summary.get("run_id"),
                imported_artifact_ids=[item.get("id") for item in imported],
                old_flow_closed=True,
            )
        else:
            _reset_authorized_action(
                state,
                node_type,
                dispatch_id=dispatch_id,
                reason=(
                    f"child status={summary.get('status')!r}; "
                    f"imported_required_outputs={len(imported)}"
                ),
            )

    if node_type == "_reviewer":
        # v3.2 根因级（2026-07 v9 dogfood）：reviewer 的产出是 **critique（信号）**，
        # 不是 deliverable。review 是否"成功"应当只取决于「有没有产出一份可读的
        # critique」，而**不是** reviewer run 自己的 status。实测教训：一份精准抓到
        # P_SK=-2.7 参考值错误（severity=critical）的 critique，因 recommended_action
        # enum 漂移 + n_concerns 类型小瑕疵把 reviewer run 判成 incomplete，旧代码
        # 就把它标 review_state='failed' 丢掉 critique_id —— 检查机制反噬检查结果。
        # 现在：只要产出了 critique 就 done（带格式告警），真 failed 仅"根本没产出"。
        # 防御：imported 可能含非 dict 项；node_inputs 可能是 str（LLM 误传 JSON 字符串）
        try:
            review_artifacts = [
                a for a in _child_produced_artifacts(summary, imported)
                if a.get("type") == "review_critique"
            ]
        except Exception:
            review_artifacts = []
        # `[-1]` 而不是 `[0]`：State.list_artifacts 的契约明写「按 created_at
        # 升序，**末位 = 最新**」。取 [0] 拿到的是**最老**那份 —— 2026-09-01
        # 本机 E2E 实测：reviewer 09:56 刚写出
        # `review_critique__experiment_critique_variance_trajectory_linear_mechanism`，
        # 账本里记下的却是 8-30 那份基线 critique，于是
        #   · flow entry 的 review_critique_artifact_id 从一开始就是陈年的；
        #   · decision_package 的「账本权威」拿到的也是陈年的（账本被同一个
        #     错误来源毒化，两边一致所以看不出分歧）；
        #   · 只剩「critique 早于本 run 开跑」这道兜底闸能拦住，连拦三轮。
        review_critique_id = (
            review_artifacts[-1].get("id")
            if review_artifacts and isinstance(review_artifacts[-1], dict)
            else None
        )
        produced = review_critique_id is not None
        ni = node_inputs if isinstance(node_inputs, dict) else {}
        target_producing_run = ni.get("producer_run_id")
        for entry in state.hook_state.get("pending_post_node_flow") or []:
            # #151/#155：匹配首审(pending) 和**人工授权过的重试**(retry_authorized)。
            # retry 成功要能把它翻成 done，否则重试出了 critique 也永远卡住。
            if entry.get("review_state") in ("pending", "retry_authorized") and (
                target_producing_run
                and entry.get("producing_run_id") == target_producing_run
            ):
                _was_retry = entry.get("review_state") == "retry_authorized"
                entry["review_attempt_count"] = int(entry.get("review_attempt_count") or 0) + 1
                entry["review_last_run_id"] = summary.get("run_id")
                if produced:
                    entry["review_state"] = "done"
                    entry["review_critique_artifact_id"] = review_critique_id
                    entry.pop("review_retryable", None)
                    entry.pop("retry_authorized_at", None)
                    entry.pop("retry_authorized_by", None)
                    entry["review_failed_reason"] = None
                    if _was_retry:
                        # #155 现象 4：retry 拿到**新** critique → 之前那轮基于
                        # "review 失败"做的 curator/decision 全部作废，必须基于
                        # 新 critique 重新走 curator → decision，否则下游会拿着
                        # 旧状态放行。
                        entry["decision_state"] = "pending"
                        entry["accepted_action"] = None
                        state.append_transcript(
                            "review_retry_succeeded_chain_reset",
                            producing_run_id=entry.get("producing_run_id"),
                            new_critique_artifact_id=review_critique_id,
                            review_attempt_count=entry["review_attempt_count"],
                        )
                    if summary.get("status") != "completed":
                        # critique 内容进决策，但如实标注它自己的 run 格式没过 qc
                        entry["review_format_warning"] = (
                            f"reviewer run status={summary.get('status')!r}"
                            f"（多半 metadata 格式没过自身 qc）；critique 内容已产出并纳入决策"
                        )
                else:
                    # #155：不再自己回到"可重试"——回到**等人工授权**。
                    # 框架不自动重试（会无限循环烧钱），必须再过一次 decision package。
                    entry["review_state"] = "failed_awaiting_human"
                    entry["review_retryable"] = True
                    entry.pop("retry_authorized_at", None)
                    entry.pop("retry_authorized_by", None)
                    entry["review_failed_reason"] = (
                        f"reviewer status={summary.get('status')!r} 且未产出 review_critique"
                        f"（第 {entry['review_attempt_count']} 次尝试）；"
                        f"final_text={(summary.get('final_text') or '')[:150]!r}"
                    )
                break
        else:
            # 没匹配到 → 兼容性日志，不阻断
            state.append_transcript(
                "post_node_flow_review_orphan",
                producer_run_id=target_producing_run,
                review_critique_id=review_critique_id,
            )

    elif node_type == "_curator":
        ni = node_inputs if isinstance(node_inputs, dict) else {}
        if ni.get("mode") in (None, "integration", "mode_1"):
            # curator 不再是 post-producing flow 的一环（wangd 2026-08-19）——
            # 它是**按需调取的后台节点**。所以这里没有任何 flow 状态迁移：没有
            # curator_state 可标 done，也没有门禁靠它解锁。
            #
            # #229 那条仍然成立：**跑了就得真跑过**。一个读到 artifact 却没成功
            # 扫描、没写 KB、最后空响应的 curator run（status 仍 completed）必须
            # 如实记成 rejected，否则调用方会以为整合过了。但这个判定不再驱动
            # 任何门禁，只驱动这条记录 —— 证据可持久化，判决不由这里做出。
            _ok, _why, _receipt = _curator_integration_verdict(summary, ni)
            state.append_transcript(
                "curator_integration_accepted" if _ok else "curator_integration_rejected",
                curator_run_id=summary.get("run_id"),
                child_status=summary.get("status"),
                verdict=(_receipt or {}).get("verdict"),
                n_targets=(_receipt or {}).get("n_targets"),
                n_kb_writes=(_receipt or {}).get("n_kb_writes"),
                n_proposals=(_receipt or {}).get("n_proposals"),
                reason=None if _ok else _why,
            )
    # Project delivery is by reference. Pin what the parent received even
    # if the child's summary is later replaced by another loop of that run.
    data_return = {}
    if node_type == "data":
        from shared.lib.data_handoff_contract import canonical_digest
        data_return["returned_artifacts_sha256"] = canonical_digest(summary.get("artifacts"))
    state.append_transcript(
        "subagent_call_end",
        **data_return,
        child_node_type=node_type,
        child_run_id=summary.get("run_id"),
        # 与 `subagent_call_start` 同一个派发身份（#1052）。按类型配对的话，后台
        # 跑完的同类型子节点会把前台那一次的记账结掉。
        dispatch_id=dispatch_id,
        child_status=summary.get("status"),
        child_turns=summary.get("turns"),
        imported_artifacts=[a["id"] for a in imported],
        pending_integration_registered=False,
        observed_files=observed_files,
        child_state_dir=summary.get("state_dir"),
    )

    # Task accounting follows the actual child outcome; completing research
    # work does not assert that its scientific conclusion passed review.
    child_status = summary.get("status")
    outcome_record = summary.get("node_task_outcome")
    task_outcome = outcome_record.get("outcome") if isinstance(outcome_record, dict) else None
    task_complete = child_status == "completed" and task_outcome not in {
        "partial", "failed", "blocked", "cancelled"
    }
    if task_id and task_complete:
        try:
            from shared.tools.library.tasks import _get_task_list
            tasks = _get_task_list(state)
            if tasks and tasks.get(task_id):
                tasks.complete(task_id, notes=f"child {node_type}[{summary.get('run_id')}] completed; review not implied")
        except Exception as exc:
            log.debug("task completion accounting failed: %s", exc)
    elif task_id:
        _task_block_best_effort(
            state,
            task_id,
            f"child {node_type}[{summary.get('run_id')}] status={child_status}",
        )

    # 子 run 写了什么，汇总进父 transcript（#973）—— 父的收尾核对与终稿陈述读的
    # 是父自己的 transcript，此前子 run 的写入只躺在这次返回值里，父对不上账。
    side_effects = _roll_up_child_writes(state, node_type, summary)

    # #143 gap 2/3：把"能否进标准 review"显式暴露给 orchestrator，
    # 别只给模糊的 status=incomplete。
    project_files = (summary.get("project_workspace") or {}).get("paths") or []
    can_start_standard_review = bool(imported or project_files or observed_files)
    review_status = "not_requested" if node_type != "_reviewer" else (
        "produced" if any(a.get("type") == "review_critique" for a in
                          _child_produced_artifacts(summary, imported)) else "unavailable")

    try:
        current_artifacts, current_paths = _child_delivery_view(state, summary, imported)
        current_delivery = {
            "status": "observed",
            "artifact_ids": [item["id"] for item in current_artifacts if item.get("id")],
            "workspace_paths": current_paths,
            "scope": "Current output candidates only; all actual child materials remain readable and review is not implied.",
        }
        observations = [item["submitted_observation"] for item in current_artifacts if item.get("submitted_observation")]
        if observations:
            current_delivery["submitted_observations"] = observations
        papers = [item["manuscript_evidence"] for item in current_artifacts if item.get("manuscript_evidence")]
        if papers:
            current_delivery["manuscript_evidence"] = papers
            state.append_transcript("manuscript_evidence_checked", papers=papers, child_run_id=summary.get("run_id"))
        opinions = [item["review_opinion"] for item in current_artifacts if item.get("review_opinion")]
        if opinions:
            current_delivery["review_opinions"] = opinions
    except (OSError, ValueError, TypeError) as exc:
        # An optional selection view cannot destroy the actual child return.
        current_delivery = {"status": "unavailable", "error_type": type(exc).__name__,
                            "scope": "Selection unavailable; actual child materials and outcome are preserved."}

    # 给 LLM 看的精简返回。
    #
    # ⚠️ 全部 `.get()`：这一段原来有四个方括号取值，而 summary 有好几个产出口
    # （正常收尾 / provider 打死后的最小等价件 / 崩溃后读回的残件），并不是每
    # 个都写全字段。实测 `KeyError: 'turns'` 8 次（最近 2026-08-20）：**子节点
    # 其实跑完了**，只因为一个装饰性的计数字段缺席，整个 run_node 调用被判成
    # 异常，产出、状态、blocker 一起丢掉，调度器只看到一句 KeyError。
    #
    # 记账字段缺席不该销毁事实。缺 status 才是真的不知道结果，按 incomplete 记
    # —— 它会照常触发下面的 task block，比 None 一路往下漂安全。
    out = {
        "status": "success" if summary.get("status") == "completed"
                  else (summary.get("status") or "incomplete"),
        "child_run_id": summary.get("run_id"),
        "child_node_type": node_type,
        "child_status": summary.get("status") or "incomplete",
        "child_turns": summary.get("turns"),
        "can_start_standard_review": can_start_standard_review,
        "review_status": review_status,
        "imported_artifacts": imported,
        "current_delivery": current_delivery,
        "observed_files": observed_files,
        "all_child_artifacts": summary.get("artifacts", []),
        "missing_required_outputs": summary.get("missing_required_outputs", []),
        "missing_input_artifact_types": summary.get("missing_input_artifact_types", []),
        "blockers": summary.get("blockers", []),
        "memory_candidates": summary.get("memory_candidates", []),
        "project_workspace": summary.get("project_workspace"),
        "final_text_preview": summary.get("final_text_preview", "")[:500],
        "child_state_dir": summary.get("state_dir"),
    }
    if state.node_type == "_orchestrator" and node_type == "_reviewer" and review_critique_id:
        from shared.lib.scientific_assessments import review_assessment_request
        # The latest critique must itself be authentic. Never fall back to an
        # earlier opinion when the actual child returned incomplete work.
        reviewer = summary.get("run_id")
        opinion = next((r for r in current_delivery.get("review_opinions", [])
                        if r["artifact_id"] == review_critique_id), None)
        sequence = ni.get("review_sequence")
        if opinion and sequence != "review_only" and study_goal_digest:
            request = review_assessment_request(state, opinion, reviewer)
            if (request and request["goal_digest"] == study_goal_digest
                    and (not ni.get("review_subject") or ni["review_subject"] == request["manuscript"])):
                out["manuscript_assessment_request"] = request
                if sequence == "before_revision":
                    state.hook_state.setdefault("_review_returns", {})[reviewer] = request
    if (node_type == "_reviewer" and task_outcome == "partial"
            and outcome_record.get("reported_by") == "reviewer_before_revision"):
        from shared.lib.scientific_assessments import returned_review_stage
        stage = returned_review_stage(state, node_inputs or {}, summary.get("run_id"), dispatch_id)
        if stage:
            out["review_stage_handoff"] = stage
            out["review_status"] = "scoped_finding_returned"
    if summary.get("deliverable_receipt"):
        out["deliverable_receipt"] = summary["deliverable_receipt"]
    if summary.get("reader_document"):
        out["reader_document"] = summary["reader_document"]
    if node_type == "analysis" and summary.get("returned_assessment"):
        assessment = summary["returned_assessment"]
        out["returned_assessment"] = assessment
        if assessment.get("finding"):
            out["final_text_preview"] = assessment["finding"][:500]
        if state.node_type == "_orchestrator":
            from shared.lib.scientific_assessments import manuscript_revision_handoff
            handoff = manuscript_revision_handoff(state, returned_assessment=assessment)
            if handoff:
                out["manuscript_revision_handoff"] = handoff
    if ((node_type == "experiment" and state.node_type == "_orchestrator")
            or (isinstance(node_inputs, dict) and node_inputs.get("study_comparison"))):
        from shared.lib.study_comparison import record_return
        comparison = record_return(state, node_type, node_inputs, summary, dispatch_id,
                                   set(child_harness.output_types),
                                   dispatch_scope=study_goal_digest)
        if comparison:
            out["study_comparison_result"] = comparison
        elif (state.node_type == "_orchestrator" and node_type == "experiment"
              and study_goal_digest and summary.get("status") == "blocked"):
            from core.result_review import resource_review
            request = resource_review(state, summary.get("run_id"))
            if request and request["goal_digest"] == study_goal_digest:
                state.hook_state.setdefault("_review_returns", {})[summary["run_id"]] = request
    if node_type == "analysis" and state.node_type == "writing" and summary.get("scientific_replan_proposal"):
        from shared.lib.scientific_assessments import for_caller
        reference = summary["scientific_replan_proposal"]
        assessment = next((row for row in for_caller(state) if row.get("project_replan")
                           and row["analysis_run_id"] == out["child_run_id"]
                           and all(row.get(k) == reference.get(k) for k in ("artifact_id", "version", "content_hash"))), None)
        if assessment:
            out.update(project_decision_needed=True, scientific_replan_proposal={
                "project_replan": assessment["project_replan"], "assessment_record": reference,
                **({"author_declared_provisional": True} if assessment.get("author_declared_provisional") else {}),
                **({"direction_choice": assessment["direction_choice"]} if assessment.get("direction_choice") else {})})
    if isinstance(summary.get("project_replan_handoff"), dict):
        out["project_replan_handoff"] = summary["project_replan_handoff"]
    if node_type == "literature" and isinstance(summary.get("literature_follow_up"), dict):
        out["literature_follow_up"] = summary["literature_follow_up"]
    if isinstance(summary.get("task_proposals"), dict):
        out["task_proposals"] = summary["task_proposals"]
    # The preview is bounded prose; corrective dispatch decisions must retain
    # their complete structured payload on the first return and in history.
    if node_type == "writing" and summary.get("status") == "failed":
        from nodes.writing.work_owner import stopped_author_result
        stopped = stopped_author_result(state, summary.get("run_id"), summary)
        if stopped:
            out["stopped_author"] = stopped
    if isinstance(summary.get("node_task_outcome"), dict):
        out["node_task_outcome"] = _parent_outcome(state, summary, imported)
        for key in (
            "dispatch_action",
            "redispatch_required",
            "artifact_id",
            "dispatch_feedback",
            "resume_contract",
            "retry_target",
        ):
            if key in summary["node_task_outcome"]:
                out[key] = summary["node_task_outcome"][key]
        _record_no_redispatch_receipt(
            state, node_type, summary, autoresolved_note=autoresolved_note
        )
    # 失败原因三元组过投影。这张"给 LLM 看的精简返回"是按名点收的 ——
    # 不点名，summary 里写得再清楚的 failure_category/failure_human 也到不了
    # 调度器嘴边，它就只能自己造句（实测造出"被框架错误打断"）。
    for key in ("failure_category", "failure_subcategory", "failure_human"):
        if summary.get(key):
            out[key] = summary[key]
    # #1081：请求了续跑但没续上 —— 必须说出来。不说的话，调用方拿到的是一份
    # 新 run 的正常 `status=success`，和"真的接着上一轮跑完了"逐字段相同，
    # 只有把入参里的 run id 和返回的 child_run_id 人工比一遍才看得出换过 run。
    # #1097 第 4 条：子 run 声明的 obligation effect 要**按名点收**地过河。
    # 这张返回是给父 LLM 和父记账用的；不点名，收据里写得再清楚也停在子 run 里。
    _effect = summary.get("child_obligation_effect")
    if isinstance(_effect, dict) and _effect:
        out["child_obligation_effect"] = _effect
        state.append_transcript(
            "child_obligation_effect",
            child_run_id=summary.get("run_id"),
            child_node_type=node_type,
            upstream_goal_effect=_effect.get("upstream_goal_effect"),
            scientific_contribution=_effect.get("scientific_contribution"),
            task_contract_revision_digest=_effect.get("task_contract_revision_digest"),
        )
    if side_effects is not None and side_effects.promised_read_only:
        # 只读派发：三类改动当场交到调度器手上 —— 它下一句就要跟用户说结果，
        # 而那次事故里的「未修改文件」正是在这一刻写出来的。
        out["side_effects"] = side_effects.as_dict(limit=20)
        out["side_effect_note"] = (
            ("⚠️ 只读约束下改动了用户源文件 —— 必须如实告诉用户改了哪些、要不要撤回。"
             if side_effects.contradiction else "本次派发带只读约束（不修改用户文件）。")
            + f"实际改动：{side_effects.counts_text()}。"
            "向用户陈述时按这三类分别说，不要说「未修改文件」。"
        )
    if task_id:
        out["task_id"] = task_id
    if autoresolved_note:
        out["framework_autoresolved_inputs"] = autoresolved_note
    if (state.node_type == "_orchestrator" and node_type in {"derivation", "experiment", "observation"}
            and out.get("failure_subcategory") == "zero_output_truncation"):
        out["research_followup"] = (
            "模型用尽输出额度，没有交付结论。这不代表科学问题无解。先查已有产物与作业，"
            "将未解问题拆成一个可核验的子问题，先保存中间公式、检验或原始数据，"
            "再用下一步验证。勿原样重复整项任务，勿把缺口当作写作局限跳过。"
        )
    if state.node_type == "_orchestrator" and dispatch_id:
        from core.continuous_research import dispatch_stage, enabled, note_child
        from core.research_followup import consider, note_comparison
        if enabled(state) and (node_type in {"analysis", "writing"} or out.get("study_comparison_result")):
            state.hook_state["_research_iteration_epoch"] = state.hook_state.get("_research_iteration_epoch", 0) + 1
        from core.research_target import binding
        same_target = launch.get("research_target_binding") == binding(state)
        # Continuous work settles only after note_child matches the launch and the receipt.
        if same_target and task_complete and not enabled(state):
            note_comparison(state, out, launch=launch)
        next_step = ""
        if same_target and task_complete and node_type in {"literature", "derivation", "experiment", "observation"}:
            next_step = note_child(state, launch, out)
        if (same_target and study_goal_digest and node_type in {"analysis", "writing"}
                and launch.get("replan_stage") == dispatch_stage(state)
                and launch.get("execution", {}).get("human_intake_ref") == state.hook_state.get("human_intake_ref")):
            from core.study_feedback import available_goal_digest
            if study_goal_digest == available_goal_digest(state):
                from core.research_iteration import note_delivery
                if node_type == "analysis":
                    from core.manuscript_evidence import invalidate_review, record_review
                    if not task_complete and launch.get("replan_stage"):
                        invalidate_review(state)
                    else:
                        if "issue_review_epoch" in launch:
                            from core.issue_review import note_assessment
                            note_assessment(state, launch, out)
                        record_review(state, launch, out, study_goal_digest)
                        next_step = note_child(state, launch, out)
                note_delivery(state, out, study_goal_digest)
                handback = bool(launch.get("assessment_subject"))
                if handback and node_type == "analysis" and enabled(state):
                    from core.result_review import incomplete_review
                    incomplete_review(state, launch)
                advice = consider(state, out, node_inputs or {}, handback=handback)
                assessment = out.get("returned_assessment") or {}
                if (handback and assessment.get("reassesses_project_replan")
                        and not assessment.get("author_declared_provisional")):
                    advice = ("On resume, keep the source and set project_replan_decision.reassessment_id "
                              "to /returned_assessment/artifact_id."
                              + ("\n" + advice if advice else ""))
                if advice:
                    out["research_followup"] = advice
        if next_step:
            out["research_followup"] = next_step + "\n" + out.get("research_followup", "")
    if dispatch_id and (state.hook_state.get("autonomy_mode") == "continuous_research"
                        or state.hook_state.get("continuous_research_context") is True):
        from core.scoped_review import observe
        observe(state, node_inputs, out, goal=study_goal_digest)
    child_dispatch.finished(state, dispatch_id, out)
    return out


def _roll_up_child_writes(parent_state: State, node_type: str, summary: dict):
    """把子 run 自开工（或自它的只读承诺）以来写过的 Project 路径汇总进父 transcript。

    读子 run 自己的 transcript（`core.side_effect_contract.reconcile_run`），所以
    子 run 汇总上来的孙辈改动也在里面 —— 一层层往上就是整棵派发树。返回那份对账
    （没有 run 目录可读时 None）；记账失败只留痕，不影响子 run 的结果交付。
    """
    root = summary.get("state_dir")
    if not root:
        return None
    try:
        from core.side_effect_contract import ROLLUP_PATH_LIMIT, reconcile_run

        rec = reconcile_run(root)
        paths = [*rec.user_source, *rec.node_evidence, *rec.bookkeeping]
        if paths:
            parent_state.append_transcript(
                "child_workspace_changed",
                child_run_id=summary.get("run_id"),
                child_node_type=node_type,
                paths=paths[:ROLLUP_PATH_LIMIT],
                truncated=len(paths) > ROLLUP_PATH_LIMIT,
                counts=rec.as_dict(limit=0)["counts"],
                child_read_only=rec.promised_read_only,
                contradiction=rec.contradiction,
            )
        return rec
    except Exception as exc:  # noqa: BLE001 —— 记账不能吞掉子 run 的交付
        parent_state.append_transcript(
            "child_workspace_rollup_failed",
            child_run_id=summary.get("run_id"),
            error=f"{type(exc).__name__}: {exc}"[:300],
        )
        return None


def _translate_run_relative_paths(rec: dict, child_root: Path) -> tuple[dict, list[str]]:
    """把 record 里指向**子 run 内真实文件**的相对路径改写成绝对路径。

    2026-08-04 e2e8 实测：postprocess 画完图，figure artifact 里写的是

        metadata.image_path = "outputs/postprocess/figures/burden_vs_coverage.png"

    这条路径相对**子 run 的根**。回填给 writing 时字符串原样搬过去，于是它在
    writing 的坐标系里指向一个不存在的地方。服务把图交了，交的是一张只在对方
    坐标系里有效的地图 —— writing 装不上，最后编了个占位框塞进论文。

    跨 run 边界搬工件时，只搬字符串不搬语义，就会这样。（同一个函数今天上午
    刚修过 provenance 被洗白 —— 同一个位置的同一类缺陷。）

    规则很保守：**只翻译真的存在的东西**。候选串必须在子 run 根下解析到一个
    真实文件才改写，否则原样保留 —— 不猜、不造。返回 (新 record, 改写清单)。
    """
    translated: list[str] = []
    mapping: dict[str, str] = {}

    def _try(s: object) -> object:
        if not isinstance(s, str) or len(s) < 4 or "\n" in s:
            return s
        if s in mapping:
            return mapping[s]
        # 整段路径试探都要接住 OSError：pathlib 的 is_file() 只吞
        # ENOENT/ENOTDIR/EBADF/ELOOP 那几类，ENAMETOOLONG(36) 会原样抛穿 ——
        # 一段长 metadata 描述（"Synthetic settling pilot dataset: 225 …"）
        # 走到这里就把整次导入炸掉：子 run 完成了，父级却丢了全部产物
        # （issue #395-1）。字符串不是路径就原样保留，不猜、不炸。
        try:
            if Path(s).is_absolute():
                return s
            cand = (child_root / s).resolve()
            if not cand.is_file():
                return s
        except (OSError, ValueError):
            return s
        # 越界保护：解析结果必须仍在子 run 根内（防 ../.. 逃逸）
        try:
            cand.relative_to(child_root.resolve())
        except ValueError:
            return s
        mapping[s] = str(cand)
        translated.append(f"{s} → {cand}")
        return str(cand)

    def _walk(v: object) -> object:
        if isinstance(v, str):
            return _try(v)
        if isinstance(v, list):
            return [_walk(x) for x in v]
        if isinstance(v, dict):
            return {k: _walk(x) for k, x in v.items()}
        return v

    out = dict(rec)
    out["metadata"] = _walk(rec.get("metadata") or {})
    # content 里同样的相对路径（markdown 图片引用等）跟着一起改，否则
    # metadata 说一套、正文说另一套，消费方读哪个都可能错。
    content = rec.get("content")
    if isinstance(content, str) and mapping:
        for old, new in mapping.items():
            content = content.replace(old, new)
        out["content"] = content
    return out, translated


def _import_required_outputs(parent_state: State, child_summary: dict, child_harness) -> list[dict]:
    """Make the child's actual readable records available to its parent.

    The historical function name is kept for recovery/test compatibility.
    required outputs describe task obligations; expected outputs describe a
    node's output catalogue. Neither grants visibility or scientific success.
    A partial/failed child may have useful bytes, with its original status and
    outcome carried alongside the unchanged provenance and quality findings.
    """
    if not child_summary.get("state_dir"):
        return []
    child_state_dir = Path(child_summary["state_dir"])
    from core.ledger import RecordStore
    from shared.lib.artifact_policy import is_run_local

    child_store = RecordStore(child_state_dir / "artifacts", child_state_dir / "records.jsonl")
    if not child_store.ledger_path.exists():
        return []

    # An isolated child may hold earlier material that its owned-output
    # summary rightly excludes. Share those local records with provenance.
    # Project-wide records already have their normal project reader.
    heads = sorted(child_store.heads().values(), key=lambda h: (h.created_at or "", h.artifact_id))
    existing_ids = {a["id"] for a in parent_state.list_artifacts()}
    imported: list[dict] = []
    for head in heads:
        if is_run_local(head.artifact_type):
            continue
        child_art = {"id": head.artifact_id, "type": head.artifact_type, "name": head.name}
        rec = child_store.record(head.artifact_id)
        if rec is None:
            log.warning("子 artifact 不在账本上：%s", child_art["id"])
            continue
        try:
            rec = dict(rec)
        except (TypeError, ValueError):
            log.warning("子 artifact 记录形状不对：%s", child_art["id"])
            continue

        # 跨 run 边界：子 run 里的相对文件引用在父 run 解析不到 —— 翻译成绝对
        # 路径，否则父节点拿到的是一张只在子 run 坐标系里有效的地图。
        rec, _path_fixes = _translate_run_relative_paths(rec, child_state_dir)
        if _path_fixes:
            parent_state.append_transcript(
                "artifact_paths_translated",
                artifact_id=child_art["id"],
                child_run_id=child_summary.get("run_id"),
                translations=_path_fixes,
            )

        meta = dict(rec.get("metadata") or {})
        fixture_origin = meta.get("_test_fixture_origin")
        if fixture_origin:
            from core.runtime_capabilities import (
                WRITING_FIXTURE_DELIVERY_CAPABILITY,
                has_runtime_capability,
            )

            if not has_runtime_capability(parent_state, WRITING_FIXTURE_DELIVERY_CAPABILITY):
                log.error(
                    "测试夹具 artifact %s 试图进入生产 parent —— 已隔离（origin=%s）",
                    child_art["id"],
                    fixture_origin,
                )
                parent_state.append_transcript(
                    "test_fixture_artifact_quarantined",
                    child_run_id=child_summary.get("run_id"),
                    artifact_id=child_art["id"],
                    fixture_origin=fixture_origin,
                )
                continue
        meta.setdefault("source_run_id", child_summary["run_id"])
        meta.setdefault("source_node_type", child_summary["node_type"])
        # ── 框架自有的产出方标记（不与上面两个 setdefault 撞车）───────────────
        # 为什么必须另起键名：`source_node_type` 在不同上下文含义**相反** ——
        #   • _import_required_outputs（这里）：产出该 artifact 的子节点
        #   • _reviewer 的 harness 契约：review_critique 里它表示**被审查对象**
        #     的来源节点（审 literature 的产物就写 literature）
        # setdefault 会保留 reviewer 先写的那个，于是导入后的 critique 上
        # `source_node_type='literature'`。PR#209 的 provenance 校验拿它当
        # "谁写的 critique"，把五次成功审稿全判成"不是独立 reviewer"、强制
        # retry_reviewer（qinp/jicq 2026-07-30 实测：5 个项目 reviewer 全
        # completed+approve，却全被要求重审）。
        # 这两个键**始终**由框架覆盖写入，节点不能伪造。
        meta["produced_by_node_type"] = child_summary["node_type"]
        meta["produced_by_run_id"] = child_summary["run_id"]
        meta["handoff_child_status"] = child_summary.get("status") or "unknown"
        outcome = child_summary.get("node_task_outcome")
        meta["handoff_task_outcome"] = (outcome.get("outcome") if isinstance(outcome, dict) else None)

        # v3.1（审计 correctness）：并行同类子节点回填同 type+name 会静默互相
        # 覆盖（artifact id = type__slug(name)）。撞 id 且来源不同 run → 名字
        # 加子 run 短 id 后缀，两份都保留。
        name = rec["name"]
        from core.state import _slug

        candidate_id = f"{rec['type']}__{_slug(name)}"
        if candidate_id in existing_ids:
            prev = parent_state.read_artifact(candidate_id) or {}
            prev_src = (prev.get("metadata") or {}).get("source_run_id")
            if prev_src and prev_src != child_summary["run_id"]:
                name = f"{name}__{str(child_summary['run_id'])[-6:]}"

        # 2026-08-04：回填也是转发 —— 顶层 provenance 保留**子 run 那份的原始
        # 来源**，而不是把父节点记成产出方。上面两个 metadata 键此前是唯一能
        # 保住真来源的地方（所以 decision_package 得先读 metadata 再退顶层）；
        # 现在顶层 provenance 是权威，metadata 保留只为兼容老消费方。
        # 尤其重要：子 run 里那份 artifact 若本身是 imported（外部材料），
        # 回填后必须仍然是 imported，否则一次 run_node 就洗白了。
        from core import artifact_provenance as _prov

        saved = parent_state.save_artifact(
            artifact_type=rec["type"],
            name=name,
            content=rec.get("content", ""),
            metadata=meta,
            provenance=_prov.forwarded(
                rec.get("provenance")
                or _prov.produced(child_summary["node_type"], child_summary["run_id"]),
                via_node_type=parent_state.node_type,
                via_run_id=parent_state.run_id,
            ),
        )
        # 回填也是转发：子 run 那份是冻结的，父 run 的本地账本里也落一行 freeze
        # （save 行里的 frozen 键一律剥掉，冻结只出自 freeze 行）。
        if meta.get("frozen"):
            parent_state.mark_frozen(
                saved["id"],
                {k: meta[k] for k in ("freeze_reason",) if k in meta},
                frozen_at=str(meta.get("frozen_at") or "") or None,
            )
        existing_ids.add(saved["id"])
        imported.append({"id": saved["id"], "type": rec["type"], "name": name,
                         **({"child_artifact_id": head.artifact_id}
                            if saved["id"] != head.artifact_id else {}),
                         "child_status": meta["handoff_child_status"],
                         "task_outcome": meta["handoff_task_outcome"]})
    return imported


def _parent_outcome(state: State, summary: dict, imported: list[dict]) -> dict:
    """A local copy may have a different id. Never point at a sibling's version."""
    from core.artifact_provenance import true_producer
    from core.ledger import sha256_text

    outcome = summary["node_task_outcome"]
    findings = outcome.get("findings")
    ref = findings.get("detail_ref") if isinstance(findings, dict) else None
    if not isinstance(ref, dict) or findings.get("version") != 1:
        return outcome
    aid = ref.get("artifact_id")
    if getattr(state, "project_worktree", None) is None:
        aid = next((a["id"] for a in imported
                    if a.get("child_artifact_id", a["id"]) == aid), None)
    report = dict(findings)
    report.pop("detail_ref")
    try:
        record = state.read_artifact(aid) if aid else None
        if (not record or ref.get("run_id") != summary.get("run_id")
                or true_producer(record)[1] != ref["run_id"]
                or sha256_text(record["content"]) != ref.get("content_hash")):
            raise ValueError
        report["detail_ref"] = {**ref, "artifact_id": aid, "version": record["version"]}
    except (OSError, ValueError, TypeError, KeyError):
        report["detail_error"] = "unavailable_to_parent"
    return {**outcome, "findings": report}


_HANDOFF_FIELDS = (
    "status",
    "child_run_id",
    "child_node_type",
    "child_status",
    "research_followup",
    "can_start_standard_review",
    "manuscript_revision_handoff", "manuscript_assessment_request",
    "literature_follow_up",
    "review_started",
    "next_action",
    "stopped_author",
    "study_comparison_result", "evidence_check", "evidence_review",
    "returned_assessment", "reader_document", "deliverable_receipt",
    "review_stage_handoff",
    "project_replan_handoff",
    "new_child_dispatched",
    "review_status",
    "project_workspace",
    "dispatch_deviations",
    "framework_autoresolved_inputs",
    "failure_category",
    "failure_subcategory",
    "failure_human",
    "missing_input_artifact_types",
    "verdict",
    "completion_kind",
    "missing_required_outputs",
    # #1097 第 4 条：压缩之后也要留住它。白名单漏掉一个新对象，
    # 父侧就退回"只看 status"，而那正是这条 issue 的形状。
    "child_obligation_effect",
    "node_task_outcome",
    "task_proposals",
    "dispatch_action",
    "redispatch_required",
    "artifact_id",
    "dispatch_feedback",
    "resume_contract",
    "retry_target",
    "blockers",
)


def _compact_run_node_result(content: str) -> str:
    """旧 run_node 结果 → 决策要点摘要（全文都在盘上，带指针）。

    真实数据（E2E v20 orchestrator checkpoint）：中段 231k tokens 里 217k 是
    run_node 结果 —— 每条 ~7k，其中派发决策真正需要的只有：status、child_run_id、
    产出了什么、错误头。子 run 的完整 summary/transcript/产物都持久化在它自己的
    run 目录和节点 Git 目录里，清掉不丢信息。
    """
    import json as _json

    try:
        d = _json.loads(content)
    except (TypeError, ValueError):
        head = (content or "")[:400]
        return f"[压缩的 run_node 结果 —— 非 JSON，前 400 字符] {head}"
    if _unknown_effect(d):
        return content  # This remains a live dispatch receipt in the parent exchange.
    keep: dict = {}
    for k in _HANDOFF_FIELDS:
        if d.get(k) not in (None, "", []):
            keep[k] = d[k]
    delivery = d.get("current_delivery")
    if isinstance(delivery, dict):
        observations = {key: delivery[key] for key in ("submitted_observations", "review_opinions", "manuscript_evidence") if delivery.get(key)}
        if observations:
            keep["current_delivery"] = observations
    post_review = d.get("post_node_review")
    if isinstance(post_review, dict):
        keep["post_node_review"] = {
            k: post_review[k]
            for k in ("review_state", "review_critique_artifact_id", "review_failed_reason")
            if k in post_review
        }
        critique = post_review.get("critique") or {}
        if isinstance(critique, dict):
            metadata = critique.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            keep["post_node_review"]["review_metadata"] = {
                k: metadata[k]
                for k in (
                    "verdict",
                    "review_subject",
                    "review_scope",
                    "unverified_checks",
                    "n_critical_concerns",
                )
                if k in metadata
            }
    arts = (d.get("produced_artifacts") or d.get("all_child_artifacts")
            or d.get("imported_artifacts") or d.get("artifacts") or [])
    if isinstance(arts, list) and arts:
        ids = [a.get("id") if isinstance(a, dict) else str(a) for a in arts]
        keep["produced_artifacts"] = ids[:20]
    if d.get("error"):
        keep["error_head"] = str(d["error"])[:300]
    rid = keep.get("child_run_id") or "?"
    return (
        "[压缩的 run_node 结果 —— 要点如下；全文在子 run "
        f"{rid} 的 summary/transcript，产物用 read_artifact 按 id 取]\n"
        + _json.dumps(keep, ensure_ascii=False)
    )


def recorded_child_dispatch(state, tool_call_id, node_type, *, after=None):
    """Find the unique native dispatch edge, including after a later parent checkpoint."""
    if not tool_call_id:
        return None
    def events(path, kind):
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if kind not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("event") == kind:
                    yield event

    starts = []
    scope = research_scope(state)
    for event in events(state.transcript_path, "subagent_call_start"):
        if event.get("research_scope") != scope:
            continue
        try:
            at = datetime.fromisoformat(event["at"].replace("Z", "+00:00"))
        except (ValueError, KeyError, TypeError):
            continue
        if (event.get("parent_tool_call_id") == tool_call_id
                and same_node(event.get("child_node_type"), node_type)
                and event.get("dispatch_id") and (after is None or at >= after)):
            starts.append(event)
    if len(starts) != 1:
        return None
    dispatch = starts[0]
    matches = {}
    for path in state.root.parent.glob("*/transcript.jsonl"):
        if path == state.transcript_path or not run_in_scope(path.parent, scope):
            continue
        for event in events(path, "run_start"):
            if (event.get("parent_dispatch_id") == dispatch["dispatch_id"]
                    and event.get("parent_run_id") == state.run_id
                    and same_node(event.get("node_type"), node_type)
                    and event.get("session_id") == state.session_id):
                matches[path.parent.name] = event
    if len(matches) != 1:
        return None
    run_id, identity = next(iter(matches.items()))
    return dispatch, run_id, identity


def _import_child_dispatch(arguments, state, tool_call_id):
    """Import a pre-handle checkpoint once, using its exact dispatch edge."""
    from core import child_dispatch

    saved = child_dispatch.checkpoint(state)
    if not saved or saved.get("tool_dispatch") != tool_call_id:
        return []
    after = datetime.fromisoformat(saved["written_at"].replace("Z", "+00:00"))
    edge = recorded_child_dispatch(state, tool_call_id, arguments.get("node_type"), after=after)
    if edge is None:
        return []
    dispatch, run_id, identity = edge
    execution = {key: value for key, value in arguments.items() if key in {
        "node_type", "node_inputs", "deliverable", "planned_stop_authorized", "planned_stop_note",
        "read_only", "task_instance_uuid", "task_contract_digest"}}
    for key in ("task_instance_uuid", "task_contract_digest"):
        if execution.get(key) and execution[key] != identity.get(key):
            return []
    for key in ("task_instance_uuid", "task_contract_digest", "task_contract_revision", "sub_run_id"):
        if identity.get(key) is not None:
            execution.setdefault(key, identity[key])
    execution.update(resume_run_id=run_id, project_id=state.project_id,
                     depth=state.depth + 1, parent_dispatch_id=dispatch["dispatch_id"])
    record = {"dispatch_id": dispatch["dispatch_id"], "node_type": arguments["node_type"],
              "execution": execution, "child_run_id": run_id,
              "task_id": arguments.get("task_id"), "autoresolved_note": dispatch.get("autoresolved"),
              "background": False}
    old = state.hook_state.get("_current_tool_call_id_being_executed")
    state.hook_state["_current_tool_call_id_being_executed"] = tool_call_id
    try:
        child_dispatch.prepare(state, record)
    finally:
        if old is None:
            state.hook_state.pop("_current_tool_call_id_being_executed", None)
        else:
            state.hook_state["_current_tool_call_id_being_executed"] = old
    state.append_transcript("legacy_child_dispatch_imported", tool_call_id=tool_call_id,
                            child_run_id=run_id, dispatch_id=dispatch["dispatch_id"])
    return child_dispatch.load(state, tool_call_id)


async def _resume_child_dispatch(state, record):
    from core import child_dispatch, job_wait
    from core.executor import RunCheckpointUnavailable
    from core.loader import load_harness
    from core.llm import LLMClient
    from core.pause import get_paused_run
    from core.research_deadline import closing, ResearchTimeExpired

    execution = {**record["execution"], "state_dir": state.root.parent,
                 "parent_state": state, "llm": LLMClient()}
    summary = None
    run_id = record.get("child_run_id")
    if research_isolation.active(state) and record.get("unconfirmed") and not run_id:
        return _unknown_child(state, record["node_type"], record["dispatch_id"])
    try:
        if run_id:
            execution["resume_run_id"] = run_id
            while run_has_live_executor(run_id) and get_paused_run(run_id) is None:
                if closing(state):
                    raise ResearchTimeExpired()
                if research_isolation.active(state):
                    # The original process still owns this dispatch. Recheck on
                    # the next turn without keeping the coordinator on this await.
                    return _unknown_child(state, record["node_type"], record["dispatch_id"], run_id=run_id)
                await job_wait.cancellable(state, asyncio.sleep(0.1))
            try:
                _, summary = child_dispatch.child_facts(state, record)
            except (OSError, ValueError) as exc:
                if not research_isolation.active(state):
                    raise
                raise child_dispatch.ChildReceiptUnavailable(str(exc)) from exc
            paused = get_paused_run(run_id)
            if paused is not None:
                summary = {"run_id": run_id, "status": "paused", "paused_run_id": run_id,
                           "pause_event": paused.pause_event.to_dict()}
        return await _run_child_dispatch(
            state, record["node_type"], execution.get("node_inputs"),
            load_harness(record["node_type"]), record.get("autoresolved_note"), execution,
            record.get("task_id"), record["dispatch_id"], record.get("dispatch_deviations"),
            summary=summary,
        )
    except (RunCheckpointUnavailable, child_dispatch.ChildReceiptUnavailable) as exc:
        # The parent can finish this exchange without pretending the original
        # operations succeeded, failed, or became safe to resubmit. The original
        # child files and any job ledger keep ownership of their effects.
        state.append_transcript(
            "child_continuation_unavailable", child_run_id=run_id,
            dispatch_id=record["dispatch_id"], reason=str(exc),
        )
        if research_isolation.active(state):
            return dict(_unknown_child(state, record["node_type"], record["dispatch_id"], run_id=run_id),
                        error_code="child_continuation_unavailable", physical_outcome="unconfirmed", error=str(exc))
        _task_block_best_effort(state, record.get("task_id"), str(exc))
        return {
            "status": "error", "error_code": "child_continuation_unavailable",
            "child_status": "interrupted", "child_run_id": run_id,
            "physical_outcome": "unconfirmed", "do_not_resubmit": True,
            "error": str(exc),
            "note": "Inspect the original child's files and job ledger before repeating its work.",
        }


def _missing_held_dispatch(saved, call_id):
    """A lost slot, even a completed sibling, is not a never-started job."""
    held = ((saved or {}).get("research_holds") or {}).get(call_id)
    if held is None:
        return False
    known = {key for key, row in saved.get("child_dispatches", {}).items()
             if row.get("call_id") == call_id and row.get("dispatch_id") == key}
    return not known or not known.issuperset(held.get("dispatch_ids") or ())


async def _recover_run_node(arguments, *, state, tool_call_id):
    from core import child_dispatch

    saved = child_dispatch.checkpoint(state)
    if _missing_held_dispatch(saved, tool_call_id):
        return None
    if "_resume_dispatch_id" in arguments:
        record = (saved or {}).get("child_dispatches", {}).get(arguments["_resume_dispatch_id"])
        if record is None or record.get("call_id") != tool_call_id:
            return None
        records = [record]
    else:
        records = None
    if "_dispatch_id" in arguments:
        record = (saved or {}).get("child_dispatches", {}).get(arguments["_dispatch_id"])
        if record is None or record.get("call_id") != tool_call_id:
            return None
        _resume_background_dispatch(state, record)
        return None
    if records is None:
        records = child_dispatch.load(state, tool_call_id)
    if not records:
        if saved and "child_dispatches" in saved:
            return True  # no child was accepted before this new-format checkpoint
        records = _import_child_dispatch(arguments, state, tool_call_id)
    if "_resume_dispatch_id" not in arguments:
        records = [record for record in records
                   if same_node(record["node_type"], arguments.get("node_type"))
                   and record.get("slot") is None]
    if len(records) != 1:
        return None
    if records[0].get("background"):
        _resume_background_dispatch(state, records[0])
        return {"result": {"status": "started_background", "child_node_type": records[0]["node_type"],
                           "child_run_id": records[0].get("child_run_id")}}
    old = state.hook_state.get("_current_tool_call_id_being_executed")
    previous_recovery = getattr(state, "_recovering_child_call", None)
    state._recovering_child_call = tool_call_id
    state.hook_state["_current_tool_call_id_being_executed"] = tool_call_id
    try:
        return {"result": await _resume_child_dispatch(state, records[0])}
    finally:
        state._recovering_child_call = previous_recovery
        if old is None:
            state.hook_state.pop("_current_tool_call_id_being_executed", None)
        else:
            state.hook_state["_current_tool_call_id_being_executed"] = old


def _resume_background_dispatch(state, record):
    from core.loader import load_harness

    name = f"child-dispatch:{record['dispatch_id']}"
    from core.cancellation import execution_for
    execution = execution_for(state)
    if any(task.get_name() == name and not task.done() for task in execution.tasks):
        return
    task = execution.create_task(_run_child_background(
        state, record["node_type"], record["execution"].get("node_inputs"),
        load_harness(record["node_type"]), record.get("autoresolved_note"),
        record["execution"], record.get("task_id"), recovery=record,
    ))
    task.set_name(name)


_DISPATCH_CONSTRAINTS_SCHEMA = {
    "type": "object",
    "description": (
        "Limits for the entire assignment and its descendants. Parent restrictions still apply. "
        "Put phase-specific ordering in the task, including when the next action becomes eligible. "
        "{external_retrieval: bool, external_download: bool, new_experiment_execution: bool, "
        "disallowed_callees: [node_type], allowed_callees: [node_type], reason: str}."
    ),
}

_DELEGATED_INPUTS_SCHEMA = {
    "type": "object",
    "description": "Optional node-specific fields alongside the task or an existing file.",
    "properties": {
        "only_sources": {"type": "array", "items": {"type": "string"}, "minItems": 1,
            "description": "Literature only. Use search_papers source IDs for explicit restrictions across all lookups. Omit for preferences, research topics or formatting styles."},
        "required_questions": {"type": "array", "items": {"type": ["string", "object"]},
            "description": "Give Literature and Writing the same explicit user questions as verbatim strings or id/text objects. Keep the conditions and disclose any evidence gaps."},
        "reconsider_direction": {"type": "boolean", "description": (
            "For Analysis: compare research directions. A plain task suffices for a specific design change. "
            "This does not request a manuscript review.")},
        "manuscript_review": {"type": "boolean", "description": (
            "Coordinator only. Explicitly commission fresh Analysis to verify the central contribution and "
            "evidence before a research manuscript. Set directly in node_inputs, without reconsider_direction.")},
        "return_artifact": {"type": "string", "description": "Select scientific_assessment when Analysis should deliver a versioned report of its findings."},
        "brief_source": {"type": "string", "enum": ["session_request"], "description": "Pass the human's original question to Analysis when that question is the assigned report."},
        "artifact_id": {"type": "string", "description": "Primary native review object when assigning a reviewer."},
        "review_subject": {"type": "object", "description": "Optionally pin the primary review object to a saved version, including a revised manuscript.",
            "properties": {"artifact_id": {"type": "string"}, "version": {"type": "integer", "minimum": 1},
                           "content_hash": {"type": "string"}}, "required": ["artifact_id", "version", "content_hash"]},
        "study_comparison": {"type": "object", "description": (
            "For Analysis or the coordinator commissioning a diagnostic experiment, observation "
            "or derivation that can change a scientific conclusion. Pin the question, decision "
            "rule and limits inside node_inputs.study_comparison. Return to Analysis for interpretation. "
            "Formal tests use their adopted contract instead."),
            "properties": {"source": {"type": "object", "description": "Use the original artifact_id. For an exact "
                          "version include BOTH version and content_hash from the same record.",
                          "properties": {"artifact_id": {"type": "string"},
                          "version": {"type": "integer"}, "content_hash": {"type": "string"}}, "required": ["artifact_id"]},
                          "direction_refs": {"type": "array", "minItems": 1, "maxItems": 4,
                              "description": "Optional additional Analysis directions actually tested by this comparison. "
                                             "A direction cited in source is already included.",
                              "items": {"type": "object", "properties": {"artifact_id": {"type": "string"},
                                  "version": {"type": "integer", "minimum": 1}, "content_hash": {"type": "string"}},
                                  "required": ["artifact_id", "version", "content_hash"], "additionalProperties": False}},
                          "question_ids": {"type": "array", "items": {"type": "string"},
                                           "minItems": 1, "maxItems": 128},
                          "issue_ids": {"type": "array", "items": {"type": "string"},
                                        "minItems": 1, "maxItems": 128,
                                        "description": "Continuous research only. Optionally link the exact open "
                                        "questions this comparison addresses by research issue ID before dispatch."},
                          "decision_rule": {"type": "string", "description": "Pre-test outcomes that would change the next action."},
                          "scope_limit": {"type": "string", "description": "What the design can and cannot establish."}},
            "required": ["source", "decision_rule", "scope_limit"]},
        "scientific_assessment_refs": {"type": "array",
            "description": "For a Writing revision, copy exact native Analysis references from the returned author dispatch. Earlier user-selected report versions remain independently available.",
            "items": {"type": "object", "properties": {"artifact_id": {"type": "string"},
                      "version": {"type": "integer", "minimum": 1}, "content_hash": {"type": "string"}},
                      "required": ["artifact_id", "version", "content_hash"]}},
        "review_timing": {"type": "string", "enum": ["current_subject"],
            "description": "Select the current manuscript as the review subject. This identifies the version; review_sequence separately describes who is waiting."},
        "review_sequence": {"type": "string", "enum": ["review_only", "before_revision"],
            "description": "Use review_only when this independent opinion is the assigned deliverable (including blind or final review). Use before_revision when the author needs an independent finding on this version before revising. For a requested revision followed by review, dispatch the author first."},
        "material_paths": {"type": "array", "items": {"type": "string"},
        "description": "For a _project review of uploaded material, the selected originals are the primary subject unless an explicit native subject is supplied. Forwarded artifacts are context."},
        "revision_items": {
            "type": "array",
            "description": (
                "Writing revisions. Give locations, source pointers and checks to the same author. "
                "Include literal before/after only if established."),
            "items": {"type": "object", "properties": {
                "concern_ids": {"type": "array", "items": {"type": "string"},
                                "description": "Original concern IDs addressed by this group."},
                "location": {"type": "string",
                             "description": "Section, claim, table or concern ID."},
                "check": {"type": "string",
                          "description": "What to verify or rebut with evidence."},
                "source": {"type": "string", "description": "Evidence pointer or line range."},
                "path": {"type": "string",
                         "description": "File relative to editable manuscript root."},
                "before": {"type": "string"}, "after": {"type": "string"},
            }, "required": ["location", "check"]},
        },
        "revision_action": {
        "type": "object", "description": "When resuming the same Writing author to address native review issues, identify that critique and its concern IDs.",
        "properties": {"critique_id": {"type": "string"}, "version": {"type": "integer", "minimum": 1},
                       "concern_ids": {"type": "array", "items": {"type": "string"}}},
        "required": ["critique_id", "concern_ids"],
    }, "writing_work": {
        "type": "object",
        "description": "Optional Writing details. Delegate a brief, report, or other standalone document with a plain task. File formats and material paths can be supplied independently.",
        "properties": {
            "scope": {"type": "string", "enum": ["standalone_document", "complete_manuscript", "focused_edit", "read_only", "unknown"],
                      "description": "standalone_document creates a new results brief, report, summary or handout, including a finished PDF with editable source. complete_manuscript authors or revises an entire research article for publication. Each can use any output format."},
            "brief_source": {"type": "string", "enum": ["session_request"],
                             "description": "Select session_request to bind the actual human brief. An optional task is attributed separately to the coordinator. Use material_paths and native assessment references for scientific evidence. Set scope to the document or edit to be delivered."},
            "editing_mode": {"type": "string", "enum": ["copyedit", "substantive", "developmental", "off"],
                             "description": "For a complete paper, restrict or authorize independent editing according to the user's brief. Omit for defaults."},
            "style_samples": {"type": "array", "items": {"type": "string"},
                              "description": "Only user-authorized prose examples also in material_paths. Use for voice, never as evidence."},
            "material_paths": {"type": "array", "items": {"type": "string"},
                               "description": "Optional existing project paths to locate material already available to the author."},
            "final_review_scope": {"type": "string", "enum": ["full"],
                                   "description": "Require a whole-paper final read when the assignment calls for it."},
            "requested_outputs": {"type": "array", "items": {"type": "string"},
                                  "description": "Requested outputs. A complete session manuscript defaults to source and pdf with a full final read. Specify source for a source-only draft."},
        },
    }},
    "additionalProperties": True,
}


# Publish and forward the same assignment fields on both dispatch paths.
_ASSIGNMENT_FIELDS = {
    "deliverable": {
        "type": "object",
        "description": (
            "仅当用户指定文件路径时填写。artifact_type 取承办节点声明的交付类型，"
            "path 相对项目根目录。保存该类型时框架自动同步文件，任务正文只描述内容要求。"
        ),
        "properties": {"artifact_type": {"type": "string"}, "path": {"type": "string"}},
        "required": ["artifact_type", "path"],
    },
    "node_type": {"type": "string", "minLength": 1, "description": (
        "Choose by the scientific question and evidence needed. The available specialists are described at dispatch."
    )},
    "task": {"type": "string", "description": (
        "State the question and the result needed back. For uncertain work identify the first finding or "
        "obstacle that would change the plan. The child has access to the project and original request."
    )},
    "verification_depth": {"type": "string", "description": (
        "Checks that matter to this decision, proportional to the claim. Forwarded to this child."
    )},
}


register_tool(
    ToolDefinition(
        name="run_node",
        workspace_access="none",
        interrupted_recovery=_recover_run_node,
        result_compactor=_compact_run_node_result,
        result_view=HandoffView(
            fields=(*_HANDOFF_FIELDS, "current_delivery", "post_node_review", "outcome", "dispatch_id",
                    "do_not_resubmit", "error_code", "error", "final_text_preview"),
            priority_paths=(
                "/research_followup", "/returned_assessment/artifact_id", "/returned_assessment/reassesses_project_replan",
                "/blockers/0/category", "/blockers/0/summary", "/blockers/0/requested_action",
                "/node_task_outcome/outcome",
                "/node_task_outcome/findings/counts", "/node_task_outcome/findings/detail_ref",
                "/node_task_outcome/findings/detail_error", "/node_task_outcome/findings/example",
                "/node_task_outcome/findings/pending",
                "/literature_follow_up/count", "/literature_follow_up/items/0/source",
                "/literature_follow_up/items/0/paper", "/literature_follow_up/items/0/page",
                "/literature_follow_up/items/0/question", "/literature_follow_up/items/0/affected_claim",
                "/literature_follow_up/items/0/claim_id", "/literature_follow_up/items/0/line",
                "/literature_follow_up/items/0/location", "/literature_follow_up/items/0/pointer",
                "/literature_follow_up/items/0/reason",
                "/returned_assessment/disposition", "/returned_assessment/direction_choice/action",
                "/project_replan_handoff", "/returned_assessment/direction_choice/distinguishing_evidence",
                "/returned_assessment/direction_choice/selected_course",
                "/returned_assessment/direction_choice/decisive_premise",
                "/returned_assessment/finding", "/returned_assessment/manuscript_implications",
            ),
        ),
        description=("Delegate a task to one ordinary node. Give a short task; the child can read the shared project and the original human request. "
            "Use node_inputs_file for existing structured JSON/YAML instead of copying it into arguments. "
            "Returns actual outputs, status and limitations. If incomplete_handoff, read the required fields or full receipt via read_tool_result before deciding. "
            "An interrupted accepted call resumes its recorded operation, without resending its parameters."),
        parameters_schema={
            "type": "object",
            "properties": {
                **_ASSIGNMENT_FIELDS,
                "assessment_ref": {"type": "string", "minLength": 1, "description": (
                    "Coordinator only. Choose a current assessment with node_type='analysis'. "
                    "For a continuous study return, use the reference alone for independent adjudication. "
                    "Otherwise task may add a question. The verified evidence and limits are retained. "
                    "Do not specify other options or use a parallel job."
                )},
                "node_inputs_file": {"type": "string", "description": "Optional existing JSON/YAML object file, using ordinary readable project coordinates. Runtime reads the exact data and checkpoints accepted inputs."},
                "node_inputs": _DELEGATED_INPUTS_SCHEMA,
                "forward_artifact_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional explicit selection of existing artifacts. Project source files remain readable directly."},
                "resume_run_id": {
                    "type": "string",
                    "description": (
                        "Exact existing run to continue. For Experiment keep the original contract "
                        "and omit task and inputs to resume the accepted assignment. Use 'fresh' "
                        "for changed tasks. A live executor is never duplicated."
                    ),
                },
                "background": {"type": "boolean", "default": False, "description": "Optional scheduling hint. Shared Project worktrees execute serially in the foreground without a resend; independent workspaces may run in the background."},
                "task_id": {"type": "string", "description": "Optional existing task-list ID for runtime progress bookkeeping. Ordinary work needs no task-list registration."},
                "task_instance_uuid": {"type": "string", "description": "Select an accepted planned task for confirmatory experiments. Omit for ordinary work."},
                "task_contract_digest": {"type": "string", "description": "Optional exact revision of the selected existing formal task. Ambiguous revisions are not chosen by recency."},
                "read_only": {"type": "boolean", "description": "Honor the user's no-source-modification requirement for this child and descendants. Existing evidence/record writes remain accurately reported."},
                "read_only_note": {"type": "string", "description": "Optional original user wording for the read-only requirement."},
                "task_constraints": _DISPATCH_CONSTRAINTS_SCHEMA,
                "planned_stop_authorized": {"type": "boolean", "description": "Whether the actual user authorizes stopping running jobs as part of this task. This does not grant other permissions."},
                "planned_stop_note": {"type": "string", "description": "Original user basis for an authorized planned stop."},
                "resource_budget": {
                    "type": "object",
                    "description": "Optional run-level resource envelope (concurrent_jobs, core_hours, disk_bytes). Inherited across the run tree; exhaustion returns budget_exhausted without blocking.",
                    "properties": {
                        "concurrent_jobs": {"type": "integer", "minimum": 1},
                        "core_hours": {"type": "number", "exclusiveMinimum": 0},
                        "disk_bytes": {"type": "integer", "minimum": 1},
                    },
                },
            },
            "required": ["node_type"],
        },
        risk_level="high",
    ),
    _run_node_tool,
)

# ── run_nodes_parallel ─────────────────────────────────────────────────────


async def _run_nodes_parallel(
    state: State, jobs: list[dict] | None = None, max_parallel: int | None = None, **_: Any
) -> dict:
    """并行起 N 个子节点。每个 job 是一个 run_node 入参 dict。

    使用 asyncio.gather + Semaphore 限制并发；失败不阻塞其它。
    返回 jobs 顺序对应的结果列表。
    """
    # jobs 非空 = schema minItems:1（派发口核）；不是数组就让它炸，注册表回头按
    # schema 报形状。job 缺 node_type 在下面 _one 里查：注册表的取值校验不核
    # **嵌套** required，这一处是它的共享检查。
    if not isinstance(jobs, list):
        raise TypeError(f"jobs 须是数组，收到 {type(jobs).__name__}")
    if "assessment_ref" in _:
        return {"status": "error", "error_code": "invalid_assessment_dispatch", "child_started": False,
                "error": "Select an assessment via run_node, not run_nodes_parallel."}
    # v1.4: owner_config 可 per-node override（state.hook_state）
    effective_max_parallel = state.hook_state.get("_subagent_max_parallel_override", MAX_PARALLEL)
    cap = min(int(max_parallel or effective_max_parallel), effective_max_parallel)
    if getattr(state, "project_worktree", None) is not None:
        cap = 1  # One real Git mutation lane; retain every job without a resend.
    sem = asyncio.Semaphore(cap)
    isolate = research_isolation.active(state)
    records = {}
    if getattr(state, "_recovering_child_call", None):
        records = {r.get("slot"): r for r in _.get("_recovery_records", [])}
    uncertain = False

    async def _one(job: dict, idx: int) -> dict:
        nonlocal uncertain
        async with sem:
            if not isinstance(job, dict) or "node_type" not in job:
                return {
                    "status": "error",
                    "error": f"job[{idx}] 缺 node_type 字段。",
                    "job_index": idx,
                }
            if "assessment_ref" in job:
                return {"status": "error", "error_code": "invalid_assessment_dispatch", "child_started": False,
                        "job_index": idx, "error": "Select an assessment via run_node, not a parallel job."}
            prior = records.get(idx)
            try:
                if isolate and prior and prior.get("finished"):
                    # The original sibling's native receipt was committed before
                    # another slot suspended. Do not re-run even its post-flow.
                    result = prior["finished"]
                elif isolate and prior and prior.get("unconfirmed") and not prior.get("child_run_id"):
                    result = _unknown_child(state, prior["node_type"], prior["dispatch_id"])
                elif isolate and (not prior or not prior.get("child_run_id")) and (
                        uncertain or research_isolation.blocked(state, "run_node", job)):
                    result = _deferred_child()
                elif isolate and prior and prior.get("background"):
                    _resume_background_dispatch(state, prior)
                    result = {"status": "started_background", "child_run_id": prior.get("child_run_id")}
                elif prior is not None:
                    result = await _resume_child_dispatch(state, prior)
                else:
                    result = await _run_node_tool(
                        state,
                        **{key: job[key] for key in _ASSIGNMENT_FIELDS if key in job},
                        _call_slot=idx,
                        background=job.get("background") is True and job["node_type"] == "_curator",
                        curate_artifact_ids=job.get("curate_artifact_ids"),
                        node_inputs=job.get("node_inputs") or {},
                        node_inputs_file=job.get("node_inputs_file"),
                        forward_artifact_ids=job.get("forward_artifact_ids") or [],
                        # 并行派发也要带任务身份（#1080 第 3 条）：漏传的话
                        # 同一批并行子 run 会各自去扫项目现状认领自己该做什么，
                        # 而那正是串行路径刚堵上的洞。serial 与 parallel 语义
                        # 必须一致（#1097 验收 1）。
                        task_instance_uuid=job.get("task_instance_uuid"),
                        task_contract_digest=job.get("task_contract_digest"),
                        # 只读约束同理（#973）：并行与串行同一语义。
                        read_only=bool(job.get("read_only")),
                        read_only_note=str(job.get("read_only_note") or ""),
                        task_constraints=job.get("task_constraints"),
                    )
            except Exception as e:
                if not isolate or not isinstance(e, UnconfirmedToolOutcome):
                    return {
                        "status": "error",
                        "error": f"job[{idx}] 异常：{type(e).__name__}: {e}",
                        "job_index": idx,
                    }
                # A typed owner can raise before the child returns a receipt.
                current = state.hook_state.get("_current_tool_call_id_being_executed")
                record = prior or next((r for r in getattr(state, "_child_dispatches", {}).values()
                                        if r.get("slot") == idx and r.get("call_id") == current), {})
                result = _unknown_child(state, job["node_type"], record.get("dispatch_id"),
                                        run_id=record.get("child_run_id"))
            if isolate and _unknown_effect(result):
                # Publish before releasing the semaphore. Already-running siblings
                # keep ownership; waiting slots must not start behind their back.
                uncertain = True
                # The child may already have detached. Guard the remaining
                # running siblings until the parent records the batch's scopes.
                if current := state.hook_state.get("_current_tool_call_id_being_executed"):
                    state.hook_state.setdefault("_unconfirmed_tool_calls", {})[current] = "run_nodes_parallel"
                result = dict(result, outcome="unknown",
                              dispatch_id=result.get("dispatch_id") or (prior or {}).get("dispatch_id"))
            return {"job_index": idx, **result}

    state.append_transcript(
        "subagent_parallel_start",
        job_count=len(jobs),
        cap=cap,
        node_types=[j.get("node_type") if isinstance(j, dict) else None for j in jobs],
    )

    # Enqueue optional indexing before occupying the shared workspace lane,
    # even if the model named the foreground job first. Preserve dispatch slots.
    ordered = sorted(enumerate(jobs), key=lambda pair: not (
        isinstance(pair[1], dict) and pair[1].get("node_type") == "_curator"
        and pair[1].get("background") is True))
    results = []
    if isolate and records:
        # Reconcile bound children first. A not-yet-started slot must not race a
        # sibling's still-unknown action on worker restart.
        bound = {idx for idx, record in records.items()
                 if record.get("child_run_id") or record.get("finished") or record.get("unconfirmed")}
        results.extend(await asyncio.gather(*(_one(job, idx) for idx, job in ordered if idx in bound)))
        ordered = [(idx, job) for idx, job in ordered if idx not in bound]
    results.extend(await asyncio.gather(*(_one(job, idx) for idx, job in ordered)))
    results.sort(key=lambda result: result["job_index"])

    state.append_transcript(
        "subagent_parallel_end",
        statuses=[r.get("status") for r in results],
    )

    # v3.1（审计 高危#13）：并行子节点的 pause 以前被埋进 failures —— 子 run
    # 的 HITL 问题永远无人回答。现在单独拎出来：paused 子 run 的 pause_event
    # 完整暴露给父 LLM（可 runtime_control(action='inject') 作答/转发给 user），
    # 且不计 failure。
    paused_jobs = [
        {
            "job_index": r.get("job_index"),
            "paused_run_id": r.get("paused_run_id"),
            "pause_event": r.get("pause_event"),
        }
        for r in results
        if isinstance(r, dict) and r.get("status") == "pause"
    ]
    out = {
        "status": "success",
        "job_count": len(jobs),
        "results": results,
        "successes": sum(1 for r in results if r.get("status") == "success"),
        "paused": len(paused_jobs),
        "failures": sum(
            1 for r in results if r.get("status") not in ("success", "completed", "pause", "skipped", "queued")
            and not (isolate and (_unknown_effect(r) or r.get("status") == "deferred"))
        ),
    }
    if isolate and results and all(r.get("status") == "deferred" for r in results):
        out.update(_deferred_child())
    if uncertain:
        unresolved = [r for r in results if _unknown_effect(r)]
        out.update(status="interrupted", outcome="unknown", do_not_resubmit=True,
                   dispatch_id=unresolved[0]["dispatch_id"],
                   unknown_dispatch_ids=[r["dispatch_id"] for r in unresolved])
    if paused_jobs:
        out["paused_jobs"] = paused_jobs
        out["note"] = (
            f"{len(paused_jobs)} 个并行子节点在等人工输入（见 paused_jobs[*]."
            f"pause_event.question）。处理：用 runtime_control(action='inject', "
            f"child_run_id=..., content=<答案>) 作答，或把问题转给 user"
            f"（request_human_input）再注入。不处理它们会一直挂起。"
        )
    return out


async def _recover_run_nodes_parallel(arguments, *, state, tool_call_id):
    from core import child_dispatch

    saved = child_dispatch.checkpoint(state)
    if not saved or "child_dispatches" not in saved:
        return None  # legacy parallel intents do not identify their accepted slots
    if _missing_held_dispatch(saved, tool_call_id):
        return None
    records = child_dispatch.load(state, tool_call_id)
    old = state.hook_state.get("_current_tool_call_id_being_executed")
    previous_recovery = getattr(state, "_recovering_child_call", None)
    state._recovering_child_call = tool_call_id
    state.hook_state["_current_tool_call_id_being_executed"] = tool_call_id
    try:
        return {"result": await _run_nodes_parallel(state, **arguments, _recovery_records=records)}
    finally:
        state._recovering_child_call = previous_recovery
        if old is None:
            state.hook_state.pop("_current_tool_call_id_being_executed", None)
        else:
            state.hook_state["_current_tool_call_id_being_executed"] = old


register_tool(
    ToolDefinition(
        name="run_nodes_parallel",
        workspace_access="none",
        interrupted_recovery=_recover_run_nodes_parallel,
        description=(
            "并行调起 N 个子节点。每个 job 是一个 run_node 入参 dict（node_type / node_inputs / "
            "forward_artifact_ids / task / node_inputs_file）。返回各 job 顺序对应的结果列表。一个失败不阻塞其它。"
            "共享 Project 工作树由运行时串行执行同一批任务，无需重发或重建 Session。"
            f"并行上限 {MAX_PARALLEL}（HARNESS_FRAMEWORK_MAX_PARALLEL 控制）。"
            "适合：对一组对象做同类调研 / 同类实验。"
            "⚠️ 同样受 callable_nodes 白名单 + 递归深度上限约束。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "jobs": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "properties": {
                            **_ASSIGNMENT_FIELDS,
                            "node_inputs_file": {"type": "string"},
                            "node_inputs": _DELEGATED_INPUTS_SCHEMA,
                            "task_constraints": _DISPATCH_CONSTRAINTS_SCHEMA,
                            "forward_artifact_ids": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "task_instance_uuid": {
                                "type": "string",
                                "description": (
                                    "可选的已有正式任务身份；普通工作不要求创建任务或合同。"),
                            },
                            "task_contract_digest": {
                                "type": "string",
                                "description": "按哪一版合同执行（同串行）。",
                            },
                            "read_only": {
                                "type": "boolean",
                                "description": "用户要求不修改文件（同串行 run_node 的 read_only）。",
                            },
                            "read_only_note": {
                                "type": "string",
                                "description": "用户原话里不许改文件的那一句（同串行）。",
                            },
                        },
                        "required": ["node_type"],
                    },
                    "description": "要并行起的子节点 job 列表。",
                },
                "max_parallel": {
                    "type": "integer",
                    "description": (
                        f"本次调用的并行上限（≤ {MAX_PARALLEL} 全局上限）。省略 = 用全局上限。"
                    ),
                },
            },
            "required": ["jobs"],
        },
        risk_level="high",
    ),
    _run_nodes_parallel,
)


# ── read_external_artifact ─────────────────────────────────────────────────


async def _read_external_artifact(state: State, run_id: str, artifact_id: str, **_: Any) -> dict:
    """读另一次 run 产出的 artifact（一般是子 run 的非 required_output 产物）。

    ## 边界就是一句话：读到的文件必须在**我自己的 runs 目录**里（issue #720）

    原来这里 sibling 未命中就回退到 `core.paths.find_run_dir`，而那个函数**按
    设计**扫 `runs_anon → projects/<any>/runs → 旧 flat → STATE_DIR`。于是拿到
    任意 run_id 就能读任意项目的产物 —— 所谓跨项目隔离只是"run_id 不在上下文
    里"的提示词级纪律。那条回退在本工具上从来没有合法用途：子 run 由
    `run_node`（本文件 `base_dir = state.root.parent`）创建，**永远是同级目录**，
    工具描述里说的 run_id 也只来自 `child_run_id`。所以删掉它，而不是给它加闸。

    删掉之后，穿越与越权收敛成同一个不变量，两次 containment 判完：

      · run 目录必须是 `state.root.parent` 的**直接子目录**
        —— `..`、`a/b`、绝对路径、指向别处的 symlink 一并出局；
      · artifact 文件必须在那个 run 的 `artifacts/` 内
        —— `../../secrets`、`../transcript` 一并出局。

    不做 id 正则：字符白名单是"长得像不像"，而这里要的是"落不落在界内"——
    后者才是真判据，且不用维护第二份形态说明。
    """
    from core.ledger import RecordStore

    from core.paths import project_run_path
    run_dir = project_run_path(state, run_id, legacy_evidence=False)
    if run_dir is None:
        return {
            "status": "error",
            "error": (
                f"读不到 run_id={run_id!r} 的 {artifact_id!r}。本工具只读**本项目**"
                f"其它 run 的产物：run_id 用 run_node 返回的 child_run_id，"
                f"artifact_id 见 child summary 的 all_child_artifacts。"
            ),
        }
    store = RecordStore(run_dir / "artifacts", run_dir / "records.jsonl")
    head = store.head(artifact_id)
    if head is None:
        return {"status": "error", "error": f"找不到 artifact：{run_id}/{artifact_id}"}
    # 账本说文件在这儿，文件本身还得真在这个 run 目录里：指向别处的 symlink 出局。
    try:
        resolved = store.abs_path(head).resolve(strict=True)
    except OSError:
        return {"status": "error", "error": f"找不到 artifact：{run_id}/{artifact_id}"}
    if run_dir not in resolved.parents:
        return {
            "status": "error",
            "error": (f"artifact {run_id}/{artifact_id} 的文件不在该 run 的目录内"
                      f"（指向 {resolved}），拒绝读取。"),
        }
    rec = store.record(artifact_id)
    if rec is None:
        return {"status": "error", "error": f"找不到 artifact：{run_id}/{artifact_id}"}
    if state.node_type == "_reviewer":
        from core.review_dialogue import reading_view
        rec = reading_view(state, rec)
        if rec is None:
            return {"status": "error", "error": "Use open_review_dialogue with your independent assessment first."}
    return {"status": "success", "artifact": rec, "path": str(resolved)}


register_tool(
    ToolDefinition(
        name="read_external_artifact",
        # 纯读：结果可用同样参数重调取回。重复调用紧凑化与压缩器都扫这个
        # 声明（core/tool_call_cache.cacheable_tools），不再各写一份名单。
        replayable_read=True,
        description=(
            "读取**本项目**另一次 run 产出的 artifact（一般是子 run 的非 required_output "
            "中间产物）。run_id 来自 run_node 返回的 child_run_id。artifact_id 在 child "
            "summary 的 all_child_artifacts 列表里。别的项目读不到 —— 那不是参数写错了。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "目标 run 的 id。"},
                "artifact_id": {"type": "string", "description": "目标 artifact 的 id。"},
            },
            "required": ["run_id", "artifact_id"],
        },
        risk_level="low",
    ),
    _read_external_artifact,
)


# ── query_project_status ───────────────────────────────────────────────────


async def _query_project_status(state: State, **_: Any) -> dict:
    """给 orchestrator 看的项目级总览。

    本次 state（orchestrator 自己的 run）的 artifacts + 项目级 KB / memory 统计 +
    可见的子 run 摘要（sibling output/<run>/summary.json）。
    """

    out: dict[str, Any] = {
        "status": "success",
        "project_id": state.project_id,
        "current_run_id": state.run_id,
        "current_node_type": state.node_type,
        "tokens_used": state.tokens_used,
        "tokens_limit": state.tokens_limit,
        "tool_calls_made": state.tool_calls_made,
    }

    # 自身 artifact
    out["artifacts"] = state.list_artifacts()

    if research_scope(state):
        from core.api import kb_stats as study_stats
        from core.memory import manual_entries

        out["memory_count"] = len(manual_entries(state))
        stats = (study_stats(state.project_id, workspace=state.project_worktree)
                 if state.project_id else {})
        out["kb_stats"] = {
            name: stats.get(name, 0) for name in ("concepts", "claims", "experiments", "chunks")
        }
    elif state.project_root and state.project_root.exists():
        # v2 存储：未消化的候选数 = "这个项目还欠多少记忆整理"。
        # 此前数的是 v1 的 memory.jsonl —— 那个文件自 2026-05 起没有写入方，
        # 所以这个计数对任何新项目都恒为 0。
        _cand = state.project_root / "memory" / "candidates.jsonl"
        out["memory_count"] = (
            sum(1 for _ in _cand.open(encoding="utf-8")) if _cand.exists() else 0
        )
        kb_stats: dict[str, int] = {}
        for entity in ("concepts", "claims", "experiments", "chunks"):
            p = state.project_root / f"kb_{entity}.jsonl"
            if p.exists():
                kb_stats[entity] = sum(1 for _ in p.open(encoding="utf-8"))
        out["kb_stats"] = kb_stats
    else:
        # 没有 project_root（ad-hoc run）—— 没有项目级记忆可数。
        out["memory_count"] = 0
        out["kb_stats"] = {}

    # 兄弟 run 摘要 —— 口径同样走 core.run_history（新→旧，取最近 20 次）
    out["recent_runs"] = [
        {
            "run_id": r.run_id,
            "node_type": r.node_type,
            "status": r.status,
            "turns": r.turns,
            "depth": (r.raw or {}).get("depth", 0),
            "artifact_types": sorted(x for x in r.artifact_types() if x),
        }
        for r in run_history.load_project_runs(state, limit=20)
    ]

    return out


register_tool(
    ToolDefinition(
        name="query_project_status",
        # 纯读：结果可用同样参数重调取回。重复调用紧凑化与压缩器都扫这个
        # 声明（core/tool_call_cache.cacheable_tools），不再各写一份名单。
        replayable_read=True,
        description=(
            "查询本项目的总体状态：当前 artifact / 项目级 KB+memory 统计 / 最近的子 run 列表。"
            "orchestrator 处理'状态查询'意图时优先用这个工具一次拿全。"
            "受管研究只列当前工作区的运行，可跨会话查看该研究的历史。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {},
        },
        risk_level="low",
    ),
    _query_project_status,
)


# ── forward_artifact 工具已删（判决拆除第三波，run_node:3593 X）────────────
# 它把 artifact 登记进 hook_state.forwarded_artifacts，而那张登记表全仓零生产
# 读者；真机制一直是 run_node(forward_artifact_ids=[...])。


# ═══════════════════════════════════════════════════════════════════════════
# v3.6 节点申诉权：request_upstream_rework
# ═══════════════════════════════════════════════════════════════════════════
#
# 三轮 E2E 的同一根因：**卡住的节点自己没有申诉渠道**。writing 发现"我的引用
# 不存在，是因为 literature 没入库那些论文"——它说不出这句话，只能 QC 失败被
# 重跑（E2E#3 连重 5 次，每次 45-50 轮）；curator 发现"7/16 chunk 没接 author，
# 这得 literature 补"——只能反复查 KB（E2E#2 单个 run 查了 51,937 次）。
#
# 唯一能说"根因在上游"的是 reviewer，而那是 LLM 自由裁量：E2E#2 全程 0 次
# redirect、110 次 proceed。所以申诉权必须交到**当事节点**手上 —— 它最清楚
# 自己缺什么。
#
# 本工具不直接调度上游（producing 节点无权自己起 run，那会绕过 review flow），
# 而是**登记一份结构化诉求**：写进 run summary 与 transcript，orchestrator 在
# 本 run 结束后据此路由。这样保持"调度权归调度器"，同时让诊断结论不再丢失。


def record_upstream_rework(state, *, target, missing, acceptance, blocking, scientific_source=None):
    """Persist a producer's request; native Writing handoffs have a versioned subject."""
    requests = state.hook_state.setdefault("upstream_rework_requests", [])
    if scientific_source:
        for prior in requests:
            if prior.get("scientific_source") == scientific_source:
                return prior
    request = {
        "requested_by_node": state.node_type, "requested_by_run_id": state.run_id,
        "upstream_node": target, "missing": missing.strip(), "acceptance": acceptance.strip(),
        "blocking": bool(blocking), "at": datetime.now(UTC).isoformat(),
    }
    if scientific_source:
        request["scientific_source"] = scientific_source
    requests.append(request)
    state.append_transcript("upstream_rework_requested", **request)
    return request


async def _request_upstream_rework(
    state: State,
    upstream_node: str,
    missing: str,
    acceptance: str,
    blocking: bool = True,
    **_: Any,
) -> dict:
    """声明"我被上游卡住了"：缺什么、需要谁补、补到什么程度算合格。

    典型场景（都来自真实 E2E）：
      - writing：被引论文没进 KB → upstream_node='literature'
      - curator：survey chunk 缺 author 接线 → upstream_node='literature'
      - postprocess：clean_results 缺单位/区间语义/样本量或坐标元数据 → upstream_node='experiment'
    """
    from core.upstream_routing import PIPELINE_ORDER, upstream_candidates

    up = canonical_node_type((upstream_node or "").strip())
    if up == state.node_type:
        return {
            "status": "error",
            "error": "upstream_node 不能是自己 —— 自己能修的就直接修，"
            "这个工具是用来申诉**上游产物不足**的。",
        }
    if up not in PIPELINE_ORDER and not up.startswith("_"):
        # 实测被填进来的第一个非法值是 'orchestrator' —— 节点想说"这事得调度器
        # 决定"，但申诉工具只收 producing 上游。光报"不是已知节点"等于把它挡在
        # 门外却不说门在哪：调度器 / 人的通道是 report_blocker。
        _hint = ""
        if up in {"orchestrator", "_orchestrator", "user", "human"}:
            _hint = (
                "\n想把问题交给调度器或人（不是让某个上游节点补产物）用 "
                "report_blocker(...)，不是这个工具 —— 本工具只受理"
                "「上游 producing 节点的产物不足」。"
            )
        return {
            "status": "error",
            "error": (
                f"upstream_node={up!r} 不是已知的上游 producing 节点。"
                f"合法取值：{upstream_candidates(state.node_type)}{_hint}"
            ),
            "valid_upstream_nodes": upstream_candidates(state.node_type),
        }
    # upstream_node / missing / acceptance 非空 = schema minLength:1，派发口核；
    # 这里不再手写第二份（判决拆除刀 1）。
    req = record_upstream_rework(state, target=up, missing=missing, acceptance=acceptance, blocking=blocking)
    return {
        "status": "success",
        "recorded": req,
        "note": (
            f"已登记上游返工诉求（{state.node_type} → {up}）。本 run 结束后由 "
            f"orchestrator 调度 {up} 补齐，再重跑本节点。"
            + (
                "你现在应当停止在本节点继续硬做：产出已完成的部分 + 明确标注该缺口，"
                "然后结束本 run。"
                if blocking
                else "非阻塞诉求：可继续完成力所能及的部分。"
            )
        ),
    }


register_tool(
    ToolDefinition(
        name="request_upstream_rework",
        description=(
            "**被上游卡住时用这个申诉，不要反复重试或硬做。**\n\n"
            "当你发现产出不达标的根因**不在你自己**、而在上游产物不足时"
            "（如：要引用的论文没进 KB、experiment_log 样本量不够、"
            "前置 artifact 缺字段），用它登记一份结构化诉求：\n"
            "  upstream_node —— 谁该补；missing —— 具体缺什么；\n"
            "  acceptance —— 补到什么程度算合格（要可机械核对）。\n\n"
            "登记后由 orchestrator 调度上游补齐再重跑你。**这比反复重写有效得多**："
            "实测同一节点连续失败 5 次、每次 45-50 轮，根因始终在上游。\n"
            "注意：只在根因确实在上游时用；自己能修的直接修。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "upstream_node": {"type": "string", "minLength": 1,
                                  "description": "该补齐的上游节点 type"},
                "missing": {
                    "type": "string", "minLength": 1,
                    "description": "非空，说清具体缺什么（哪些 artifact / 字段 / 证据量）——"
                                   "不要写'资料不足'这种没法验收的描述。",
                },
                "acceptance": {
                    "type": "string", "minLength": 1,
                    "description": "非空，说清补到什么程度算合格（可机械核对的标准），"
                                   "否则上游补完仍不知道够不够。",
                },
                "blocking": {
                    "type": "boolean",
                    "description": "true=没有它本节点无法完成（默认 true）",
                },
            },
            "required": ["upstream_node", "missing", "acceptance"],
        },
    ),
    _request_upstream_rework,
)


# ═══════════════════════════════════════════════════════════════════════════
# v3.7.2 修订基线：节点必须能读到**自己上一次**的产物
#
# E2E-3 现场（决定性证据）：writing 第 1 次跑 31 轮，产出完整 manuscript、62 项
# preflight 全过，只挂 1 条 check。orchestrator 给出的重试指令是精准的：
#   "Previous run failed ONLY because of \cite{prereg} placeholder citation."
# 但第 2 次跑仍然**从零重做整条流水线**（重跑 audit → 重建 preflight plan → 重新
# prepare project → 重写全文），50 轮撞上限、烧 4.3M token，反而挂了 5 条 check。
#
# 根因不是反馈质量，是**能力缺失**：上一次的 manuscript 根本没交回给它。失败 run
# 的 deliverable 被 v3.1 隔离规则挡在父 state 外（正确 —— 半成品不该成为
# auto-forward 候选、绕过 review/curator/decision 三道门），而 writing 拿不到
# read_external_artifact（持有面是 _reviewer / _curator / experiment 三家 ——
# 2026-09-01 更正：原文写"不在任何 producing 节点的白名单里"，与
# experiment/harness.yaml:430 矛盾）。于是"改一个 bib 条目"这种 2 轮的活，只能
# 走成一次完整重做。
#
# 修法刻意收窄：不给 producing 节点通用的 read_external_artifact（那会开新洞 ——
# writing 可以去读 experiment 失败的产物当上游输入，绕过 auto-forward 门禁），
# 而是给一个**按构造就封死跨节点、跨项目**的窄工具：只能读本 node_type 在本
# project 里自己以前那些 run 的产物。隔离不变量不动：产物仍不进父 state、仍不能
# auto-forward、本轮产出仍要重新过全套门禁。


async def _read_own_prior_attempt(
    state: State, artifact_id: str, run_id: str | None = None, **_: Any
) -> dict:
    """读**自己**上一次（或指定 run_id）产出的 artifact，用于增量修订。"""
    self_node = state.node_type or ""
    prior = _prior_runs_of(state, self_node)
    if not prior:
        return {"status": "error", "error": "本项目里本节点没有更早的 run —— 没有可修订的基线。"}
    if run_id:
        match = [r for r in prior if r.run_id == run_id]
        if not match:
            # load_runs 已按 node_type + project 过滤 —— 别人的 run 根本不在
            # prior 里，跨节点/跨项目按构造读不到，不靠这里再判一次。
            return {
                "status": "error",
                "error": (
                    f"run_id={run_id!r} 不是本节点（{self_node}）在本项目里的历史 run。"
                    "本工具**只能**读你自己以前的产物；别人的产物走正常的上游转发。"
                ),
            }
        target = match[0]
    else:
        # 和 _revision_baseline_note 走**同一个入口** —— note 广告哪一次，
        # 默认就读哪一次（PR#200 的教训）。
        target = _baseline_run(state, self_node, prior) or prior[0]

    # ── 产物落点：先问漏斗，再退回 run-local 缓存 ─────────────────────────
    #
    # 这行原来只看 `target.state_dir / "artifacts"` —— 那是 v2.1 **之前**的
    # 落点。PR #346 把产物锚点搬进了节点的 Git 目录（`<worktree>/<node>/
    # artifacts/`，run-local 目录在 `.research/cache/` 下、是 gitignored 的），
    # 这个工具没跟着改。
    #
    # 后果实测（v22，那轮**跑出了论文**）：本工具 **48 次调用、48 次失败**，
    # 失败率 100%。而报错还附着 `available_artifact_ids`（那份列表来自 run
    # 记录，逻辑上确实存在）—— agent 看到"没有 X"同时又看到 X 在清单里，
    # 只能一遍遍重试。这就是"agent 的韧性掩盖框架缺陷"的标本。
    #
    # 更深一层：v2.1 之后**同一节点的所有 run 写同一个目录**，"上一次 run 的
    # 产物"和"当前产物"是同一个文件路径（历史版本在 Git 里）。所以正确做法是
    # 走 state 的查找入口拿到当前落点。没绑 worktree 的 run（CLI / fixture 跑法）
    # 没有这个共用目录，上一次的产物只在它自己的 run 本地账本里 —— 那条路走下面。
    rec = state.read_artifact(artifact_id)
    if rec is None:
        from core.ledger import RecordStore

        _run_local_store = RecordStore(target.state_dir / "artifacts", target.state_dir / "records.jsonl")
        rec = _run_local_store.record(artifact_id)
    if rec is None:
        have = [a.get("id") for a in target.artifacts if isinstance(a, dict)]
        return {
            "status": "error",
            "error": (
                f"找不到 artifact {artifact_id!r}（在本节点的产物目录与 run "
                f"{target.run_id} 的缓存里都找过）。"
                + (f" 本节点已有：{', '.join(str(x) for x in have[:8])}" if have else "")
            ),
            "available_artifact_ids": have,
        }
    return {
        "status": "success",
        "from_run_id": target.run_id,
        "from_run_status": target.status,
        "artifact": rec,
        "note": (
            "这是你自己上一次的产物。它**没有**通过门禁，不能直接当成品交差；"
            "但你应当在它基础上**改**，而不是从零重做。"
        ),
    }


register_tool(
    ToolDefinition(
        name="read_own_prior_attempt",
        replayable_read=True,
        description=(
            "读**你自己**上一次 run 产出的 artifact，作为本次修订的基线。"
            "被重新调起（revise/retry）时**先调它**：在上一版基础上改，"
            "比从零重做又快又稳 —— 重做会丢掉上一版已经做对的部分。"
            "⚠️ 只能读同一研究中本节点的历史产物；"
            "别人节点的产物走正常的上游 artifact 转发。"
        ),
        parameters_schema={
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "要读的 artifact id（见节点输入里的修订基线清单）。",
                },
                "run_id": {
                    "type": "string",
                    "description": "可选。默认读最近一次；指定则读那一次。",
                },
            },
            "required": ["artifact_id"],
        },
        risk_level="low",
    ),
    _read_own_prior_attempt,
)
