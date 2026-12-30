"""agent loop：LLM ↔ 工具调用循环，直到模型自己决定结束。

每一轮：
  1. 跑 on_turn_start hooks，把它们想 inject 的 system 消息加到 messages
  2. 把当前消息历史（连同工具 schema）发给 LLM
  3. 跑 on_llm_response hooks（只观察）
  4. 如果 LLM 返回了 tool_calls，通过 tool_registry 调度执行，并把结果作为 tool 消息追加
  5. 跑 on_turn_end hooks，把它们想 inject 的 system 消息加到 messages
  6. 重复，直到 LLM 不再调用工具，或达到 max_turns
  7. 跑 on_end hooks

每一步都会写入 transcript（state.append_transcript）。

Hook 系统让 owner 在不动 agent_loop 本身的前提下扩展行为。详见
core/loop_hooks.py。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import httpx

from . import context_view as _ctx_view
from . import loop_hooks, tool_registry
from . import summarizer as _summarizer
from . import tool_call_cache as _tool_cache
from .conversation_store import msg_to_jsonable, render_context_change, restore_messages

#: 工作集（工具结果活副本）最多占 context window 的多少。
#:
#: 工具结果的预算不再是固定份额 —— issue #710：0.45×窗（这里）、0.5×窗
#: （清除层）与真实剩余空间三个数各自为政，三层全绿、网关 400。预算的唯一
#: owner 是 `summarizer.derived_tool_budget_bytes`：窗口减去其余一切现算。
#: 0.45 收编为 `summarizer.WORKING_SET_SHARE_CAP`，降级为上限。
from .harness import NodeHarness
from .llm import (
    LLMClient,
    LLMHTTPError,
    LLMMessage,
    context_overflow_numbers,
    framework_notice,
)
from .pause import (
    PausedRunContext,
    PauseEvent,
    clear_pause,
    register_pause,
)
from .state import State
from .tool_call_recovery import parse_tool_arguments
from .turn_timing import TurnTiming

log = logging.getLogger("agent_loop")


# ── 进度 sink（P1-8：turn 进行中可视化）────────────────────────────────────
# chat.py 把一个回调注册进来；agent_loop 在每次工具调度后调用它打一行 dim 进度。
# 进程级全局（一个 chat session 一个进程）。只用于 UI，绝不影响控制流：sink 抛
# 异常被吞。子节点（run_node 起的 child run）的工具调用也会经过这里 → 长 child
# run 不再是"处理中"黑箱（实测痛点 A7）。默认 None = 无 UI（dogfood / 单测静默）。
_PROGRESS_SINK = None



# ── 循环为什么停：两件事，两个名字（2026-08-11）─────────────────────────────
#
# 本模块的注释一直写着：
#     "completed"：LLM 自己决定停止（不再调工具）**或达到 max_turns**
# 两件完全不同的事记成同一个状态，下游就分不出"做完了"和"被切断了"。
#
# 代价（E2E v23 实测，空转三轮 ≈ 三小时）：experiment 在第 40 轮被截断，
# 模拟全跑完但没做 MSD 分析；框架记 `final_status: completed`，决策层看不出
# 交付物残缺，于是在 retry_reviewer 和 retry_curator 之间来回，一轮一小时。
#
# 这里只**记事实**，不改判决 —— 轮次用尽不是失败（已经跑完的模拟是真产出），
# 它只是**没做完**。判决仍归 reviewer / 决策层，但它们现在看得见。
STOP_FINISHED = "finished"          # 模型自己不再调工具
STOP_MAX_TURNS = "max_turns"        # 撞上轮次上限被切断


def set_progress_sink(fn) -> None:
    """注册进度回调 fn(state, tool_name, args)。传 None 清除。"""
    global _PROGRESS_SINK
    _PROGRESS_SINK = fn


def _emit_progress(state: State, tool_name: str, args: dict) -> None:
    if _PROGRESS_SINK is None:
        return
    try:
        _PROGRESS_SINK(state, tool_name, args)
    except Exception:
        pass


# 永远启用的 hook —— 即使 owner 没写在 harness.loop_hooks 里
# memory_delta 注入新 memory；kb_delta 注入新 KB 条目（concept/claim/synthesis/evidence）
# turn_budget always-on（2026-08-11）：每个节点都有轮次预算，漏开就是
# "被切断还不知道为什么"。走 opt-in 还意味着要逐个改节点 yaml —— 而
# 6 个 producing 节点归 owner 管，框架不该靠他们逐个补才生效。
# `memory_onboarding` 是**始终启用**的，不是 producing 默认 —— 上一代
# `pre_run_briefing` 挂在 producing 默认里，而 `_curator` / `_orchestrator`
# 因为下划线前缀被排除在外，于是调度和策展这两个最需要"本组已知什么"的
# 节点从来收不到任何记忆（2026-08-21 审计实测）。记忆没有节点例外。
#
# `org_orientation` 同理（2026-09-24）：它自己按节点判给谁（立问题 / 定方向的那几个），
# 却要靠各节点的 harness.yaml 挂上 —— 结果只有 `_orchestrator` 挂了，hypothesis 名单上有、
# 一次都没收到过「本组已知」。送达是框架的事，不是节点自己选的。
_ALWAYS_ON_HOOKS = ["memory_delta", "kb_delta",
                    "turn_budget", "memory_onboarding", "law_review_gate",
                    "org_orientation"]

# v3.1：producing 节点（node_type 不以 "_" 开头）默认启用的 hook。
# owner 可在 harness.yaml 用 loop_hooks_disable: [...] 显式关。
# 目前为空：唯一的成员 `pre_run_briefing` 已被 `memory_onboarding` 取代，
# 而后者对所有节点始终启用（见上）。机制保留 —— 它本身是对的。
# （reflection 仍是 opt-in —— token 代价大，按节点选择性开）
_DEFAULT_PRODUCING_HOOKS: list[str] = []

# issue #223：finish_reason=length 且没发出 tool_call 时，最多再给几次机会
# （每次都注入"只回一个工具调用或一句短话"的强约束）。env 可调。
_TRUNCATION_RETRIES = int(os.environ.get("HARNESS_TRUNCATION_RETRIES", "2") or 0)
# 截断重试时把输出预算翻倍（E2E-5b 实测根因）：原来的恢复只注入一段"这轮请只做
# 一件事"的提示词，**但绑定约束是那个数字，提示词改不动它**。现场三轮
# completion_tokens 精确等于 12000、content=0、tool_calls=0 —— 同样的输入配同样
# 的上限，必然得到同样的结果，注两次提示词也没用。
# 这就是调度层那条"没有增量就别重试"的不变量在 LLM 这一层的缺席：重试必须带上
# **机械层面的真变化**，不能只改措辞。
_TRUNCATION_BUDGET_FACTOR = float(
    os.environ.get("HARNESS_TRUNCATION_BUDGET_FACTOR", "2") or 2)
_TRUNCATION_BUDGET_CEILING = int(
    os.environ.get("HARNESS_TRUNCATION_BUDGET_CEILING", "32768") or 32768)

# ── 空轮事务性（E2E-5a 事故：22 轮空响应、每轮 +2118 token 单调发散）─────────
# 空轮 = 无工具调用 + 无正文的一轮。回滚后重试的退避序列（秒）；容量型空轮
# （压缩会触发）不等待 —— 那是一次更小的、不同的尝试。总计约 10 分钟，用尽后
# 交上层：节点 run 归 infra 账重派，continuous orchestrator 由 chat 层无限驻定重放。
_VOID_RETRY_DELAYS = tuple(
    float(s) for s in (os.environ.get(
        "HARNESS_VOID_RETRY_DELAYS", "20,40,80,160,320") or "20,40,80,160,320"
    ).split(","))
# 容量证据门槛：completion ≤ 此值才算真解码退化（与 llm.py 的
# _DEGENERATE_COMPLETION_MAX 同义，值上放宽一点容忍个别噪声 token）。
_VOID_COMPLETION_MAX = int(os.environ.get("HARNESS_VOID_COMPLETION_MAX", "8") or 8)

# ── 发送前不变量 + context 超限 400 自愈（issue #710）─────────────────────────
#: 输出预算被发送闸收缩时的下限：再小的一轮也得装得下一次像样的工具调用。
_MIN_OUTPUT_TOKENS = int(os.environ.get("HARNESS_MIN_OUTPUT_TOKENS", "4096") or 4096)
#: context 超限 400 的有界重试：每次重试前校准已被服务端权威数字修正过，
#: 连撞两次以上 = 修正不收敛，是结构性问题，抛回上层归因。

def interrupted_result(state, messages, *, where: str) -> LoopResult:
    """Close the conversational protocol without claiming unknown tool effects."""
    from core.cancellation import signal_for
    signal = signal_for(state) or {"reason": "execution interrupted"}
    pending = {}
    for message in messages:
        if message.role == "assistant":
            for call in message.tool_calls or []:
                pending[call["id"]] = (call.get("function") or {}).get("name", "unknown")
        elif message.role == "tool":
            pending.pop(message.tool_call_id, None)
    for call_id, name in pending.items():
        messages.append(
            LLMMessage(
                role="tool",
                tool_call_id=call_id,
                name=name,
                content=json.dumps(
                    {
                        "status": "interrupted",
                        "outcome": "unknown",
                        "note": (
                            "Execution interrupted before a result was recorded. "
                            "Verify existing effects before retrying."
                        ),
                    }
                ),
            )
        )
    state.append_transcript("loop_cancelled", reason=signal.get("reason"),
                            requested_by=signal.get("requested_by"), where=where)
    _persist_messages_checkpoint(state, messages,
                                 turn=int(state.hook_state.get("_current_turn") or 0))
    return LoopResult(final_text=f"(interrupted: {signal.get('reason')})",
        turns=int(state.hook_state.get("_current_turn") or 0), messages=messages,
        status="cancelled", terminal_cause="external_kill",
        cancel_meta={**signal, "cancelled_at": where,
                     "cancelled_at_turn": int(state.hook_state.get("_current_turn") or 0)})

_CTX400_MAX_RETRIES = 2



async def _void_backoff_sleep(state, delay_s: float) -> None:
    from core.cancellation import run
    await run(asyncio.sleep(delay_s), where="empty_response_backoff", state=state)


# ── 请求可重建性（issue #734，抄 DSH「模型看到的一切都在日志里」）─────────
#
# 不变量（投影替换与驱逐也记录 context_rendered）：**每一轮请求的
# messages 都能仅凭 transcript 逐字节重建**。为此：
#   - loop_seed 记初始 messages 全文（含 system prompt —— probe 事故的教训：
#     "system 在不在场"必须能从日志直接回答）
#   - 每条中途注入记全文（hook_injection.contents / framework_notice_injected /
#     user_message_injected.notice_texts），不再只有 200 字 preview
#   - llm_response 记 tool_calls_full + reasoning_content；tool_result 记
#     appended 的精确 content 与 tool_call_id
#   - llm_request 带 request_digest/request_bytes —— 重建结果与它对账
# 压缩、驱逐和传输规范化统一提交可回放的投影变更，不再绕过请求日志。

_DIGEST_FIELDS = ("role", "content", "tool_calls", "tool_call_id",
                  "name", "reasoning_content")


def digest_messages(messages: list) -> tuple[int, str]:
    """Provider-facing message fields only, excluding local rendering identity.

    canonical 序列化 + sha256。任何一层想核对"模型到底收到了什么"，
    用同一个函数算，别各自近似（同一个问题一个真相源）。"""
    import hashlib
    canon = json.dumps(
        [{k: getattr(m, k, None) for k in _DIGEST_FIELDS} for m in messages],
        sort_keys=True, ensure_ascii=False, default=str)
    raw = canon.encode("utf-8")
    return len(raw), hashlib.sha256(raw).hexdigest()


def _inject_notice(state, messages: list, *, turn: int, source: str,
                   text: str) -> None:
    """框架中途插话的唯一入口：追加 + 全文留痕。

    直接 `messages.append(framework_notice(...))` 会让那句话只活在内存里 ——
    transcript 重建不出请求，注入类事故只能靠抓真请求取证。"""
    from core.llm import framework_notice
    message = framework_notice(text)
    slots = {
        "progress_breaker_warn": "progress_warning",
        "truncation_recovery": "truncation_recovery",
        "delegation_adjusted": "delegation_direction",
        "delegation_guidance": "delegation_direction",
        "research_iteration": "research_iteration",
    }
    message.context_slot = slots.get(source)
    messages.append(message)
    state.append_transcript(
        "framework_notice_injected", turn=turn, source=source, text=text)
    if message.context_slot:
        from core.context_lifecycle import _slot
        from core.conversation_store import render_context_change
        retained = [m for m in messages if m is message or _slot(m) != message.context_slot]
        render_context_change(state, messages, retained, turn=turn, source=source)


#: 并行预执行的并发上限（CC 的合批上限是 10；科研工具多为网络/盘 IO，6 够用
#: 且不至于把 provider / 文件系统打成尖峰）。
_PARALLEL_TOOLS_MAX = 6


def _parallel_tools_enabled() -> bool:
    """`HARNESS_PARALLEL_TOOLS=off` 一键退回纯串行。改动波及每个节点每一轮的
    工具派发，必须留一条不改代码就能撤退的路（同 skills v3.9 的 kill switch）。"""
    return (os.environ.get("HARNESS_PARALLEL_TOOLS") or "on").strip().lower() != "off"


async def _pre_execute_safe_prefix(
    state, harness, tool_calls: list[dict], *, turn: int, tool_request=None,
) -> dict[str, dict]:
    """连续安全**前缀**合批并发（issue #736，抄 CC 的按输入判 + 合批）。

    返回 {call_id: {"result": ...} | {"exception": BaseException}}；主循环在
    原来的执行位点按原顺序消费 —— transcript / 缓存 / 工作集 / pause 的记账
    路径一个字节不变，只有「真正执行」这一步被提前并发了。

    安全判据（fail-closed，判不出 = 串行）：
      - 工具自声明 `replayable_read`（纯读；与压缩契约同一个声明面 ——
        护栏扫声明不写名单，新工具不声明就默认串行）
      - args JSON 解析成功、工具在本节点白名单内

    只并发**前缀**：第一个不安全/不可判调用之后的一切保持惰性串行。串行
    语义里排在写操作后面的读会看到写的效果 —— 把它们提前执行会打破
    read-after-write 顺序。段长 <2 没有并发收益，不起 gather。

    已知偏差（都只涉及纯读工具，无副作用）：
      - 前缀中某调用随后在主循环命中"结果已在上文"缓存时，这次预执行白跑；
      - 前缀执行后，主循环里更早的调用若触发 pause，其后调用的合成消息说
        "未执行"，而预执行其实读过 —— 结果被丢弃，对世界无影响。
    """
    if not _parallel_tools_enabled() or len(tool_calls) < 2:
        return {}
    from core.tool_call_cache import cached_receipt, read_revision, request_key
    from core.tool_call_cache import is_cacheable as _replayable

    # 缓存视野：工作集不在场时整段放弃（主循环的缓存判据依赖它，这里看不见
    # 它看得见的东西就别抢跑 —— fail-closed）。
    _view = _ctx_view.get(state)
    if _view is None:
        return {}

    prefix: list[tuple[dict, dict]] = []
    _seen_keys: set[str] = set()
    for call in tool_calls:
        name = call["function"]["name"]
        try:
            args = parse_tool_arguments(call["function"].get("arguments"))
        except ValueError:
            break                       # 崩坏 args：主循环的修复路径处理
        if name not in harness.tools or not _replayable(name):
            break                       # 第一个不安全调用，前缀到此为止
        # 与主循环**同一个**缓存判据（is_live）/ 同一个 key（cache_key），
        # 不另写一份会分叉的近似：
        #   - 答案已活在上文 → 主循环会命中"已在上文"指针，预执行是白跑
        #   - 批内同 key 重复 → 只预执行第一份；后续槽位落回主循环时，第一份
        #     已入账，缓存照常命中 —— 与串行语义逐字节一致（51,937 次
        #     search_kb 的教训：重复读必须走缓存，不许被并行化放大）
        if _view.is_live(name, args) or cached_receipt(state, name, args):
            break                       # 会命中缓存的调用留给主循环；其后不抢跑
        key, _ = request_key(state, name, args)
        if key in _seen_keys:
            break                       # 批内重复：第一份之后的留给缓存
        _seen_keys.add(key)
        prefix.append((call, args))
    if len(prefix) < 2:
        return {}

    state.append_transcript(
        "parallel_tool_dispatch", turn=turn, count=len(prefix),
        names=[c["function"]["name"] for c, _ in prefix])

    sem = asyncio.Semaphore(_PARALLEL_TOOLS_MAX)

    async def _one(call: dict, args: dict):
        async with sem:
            name = call["function"]["name"]
            revision = read_revision(state, name, args)
            if tool_request is None:
                return await tool_registry.execute(name, state, **args), revision
            return await tool_request.execute(name, state, args), revision

    results = await asyncio.gather(
        *[_one(c, a) for c, a in prefix], return_exceptions=True)
    out: dict[str, dict] = {}
    for (call, _), res in zip(prefix, results):
        if isinstance(res, BaseException):
            # 不在这里抛：串行语义下异常发生在**它自己的位点**，前面的调用
            # 已完成记账。留到主循环该调用的槽位再 raise，两种模式下
            # messages / transcript 形状一致。
            out[call["id"]] = {"exception": res}
        else:
            result, revision = res
            out[call["id"]] = {"result": result, "revision": revision}
    return out


def resolve_enabled_hook_names(harness) -> list[str]:
    """本次 run 实际启用哪些 hook：始终启用的 + producing 默认 + harness 声明的
    （去重保序，再扣掉 loop_hooks_disable，但 _ALWAYS_ON_HOOKS 不可关）。

    抽成函数供 executor 复用（issue #166）：QC 契约校验现在在 executor 里
    dispatch 之前做（custom_loop 节点绕过 run_loop，见那里的注释），必须跟这里
    用**同一份**启用集 —— 否则 executor 只看 harness.loop_hooks 会漏掉
    always-on / 默认 hook，把它们 emit 的事件误报成"没有提供方"。
    """
    hook_names: list[str] = list(_ALWAYS_ON_HOOKS)
    if harness.node_type == "editor":
        # No organizational memory or changing project context during an
        # isolated reading. Budget and policy checks still apply.
        hook_names = ["turn_budget", "law_review_gate"]
    # v3.1（审计 高危#14 接线）："经验改变行为"不再依赖每个 owner 记得在 yaml
    # 里写。owner 明确不要某个默认 hook：harness.yaml 写
    # loop_hooks_disable: [<name>]（_ALWAYS_ON_HOOKS 不可关）。
    if not harness.node_type.startswith("_"):
        for name in _DEFAULT_PRODUCING_HOOKS:
            if name not in hook_names:
                hook_names.append(name)
    for name in harness.loop_hooks:
        if name not in hook_names:
            hook_names.append(name)
    disabled = set(getattr(harness, "loop_hooks_disable", []) or [])
    if disabled:
        hook_names = [n for n in hook_names
                      if n not in disabled or n in _ALWAYS_ON_HOOKS]
    return hook_names


# ── 终态三分型（issue #735，抄 grok 的 Stop / StopCancelled / StopFailure）──
#
# 「用户打断 / 轮次上限 / 熔断 / provider 故障 / 模型自己收尾」在旧 status 词表
# 里挤成一团（max_turns 被记成 "completed" —— 截断和做完从此分不开）。三分型：
#
#   stop      —— 模型自己合法收尾（含 hook 判定的确定性终局）
#   cancelled —— 被**外因**切断：外部取消、轮次上限。工作本身没失败。
#   failure   —— 自身/供给侧失败：退化复读、协议熔断、进展熔断、provider 空响应
#   suspended —— pause 等 HITL resume。不是终态，等价于「还没结束」。
#
# `terminal_cause` 是唯一真相源；kind 与旧 status 都由下表派生 —— 同一个问题
# 不留第二个可分叉的答案。新加终止路径必须先来登记 cause，漏登记在构造时
# KeyError（fail loud），不会静默落进某个默认档。
TERMINAL_STOP = "stop"
TERMINAL_CANCELLED = "cancelled"
TERMINAL_FAILURE = "failure"
TERMINAL_SUSPENDED = "suspended"

#: cause → (kind, 旧 status 投影)。旧 status 是老读者的词表（executor/chat 按它
#: 路由），本表**冻结现状**：turn_cap 在旧词表里一直是 "completed"，迁移读者前
#: 不改字节 —— 但 kind 说真话（cancelled）。
_TERMINAL_CAUSES: dict[str, tuple[str, str]] = {
    "model_finished":          (TERMINAL_STOP, "completed"),
    "research_unresolved":     (TERMINAL_STOP, "incomplete"),
    "research_deadline":       (TERMINAL_STOP, "incomplete"),
    "delegation_recalled":     (TERMINAL_STOP, "incomplete"),
    "hook_terminal_completed": (TERMINAL_STOP, "completed"),
    "turn_cap":                (TERMINAL_CANCELLED, "completed"),
    "external_kill":           (TERMINAL_CANCELLED, "cancelled"),
    "degenerate_repetition":   (TERMINAL_FAILURE, "failed"),
    "protocol_circuit_break":  (TERMINAL_FAILURE, "failed"),
    "progress_circuit_break":  (TERMINAL_FAILURE, "failed"),
    "read_progress_exhausted": (TERMINAL_FAILURE, "failed"),
    "hook_terminal_failed":    (TERMINAL_FAILURE, "failed"),
    "provider_void":           (TERMINAL_FAILURE, "void"),
    "provider_protocol":       (TERMINAL_FAILURE, "incomplete"),
    "memory_output_violation": (TERMINAL_FAILURE, "incomplete"),
    "output_limit":            (TERMINAL_FAILURE, "incomplete"),
    "pause_event":             (TERMINAL_SUSPENDED, "paused"),
    "completion_suspended":    (TERMINAL_SUSPENDED, "suspended"),
    "node_work_yield":         (TERMINAL_SUSPENDED, "suspended"),
    "unconfirmed_cancellation": (TERMINAL_FAILURE, "incomplete"),
    "unattended_blocker":      (TERMINAL_FAILURE, "incomplete"),
    "science_goal_paused":     (TERMINAL_SUSPENDED, "incomplete"),
}


@dataclass
class LoopResult:
    """模型停止后，loop 返还的内容。

    `terminal_cause` / `terminal_kind`（#735）：怎么结束的、算谁的 —— cause 是
    唯一真相源，kind 与 status 由 `_TERMINAL_CAUSES` 派生。构造时显式传的
    status 会与表核对，不一致直接抛错（两个字段不允许各自演化）。

    status 字段（老读者词表，保留兼容；语义如实版）：
      - "completed"：模型自己收尾（cause=model_finished / hook_terminal_completed）
                     **或达到 max_turns（cause=turn_cap，kind=cancelled ——
                     旧词表分不开这两者，新读者请看 terminal_kind）**
      - "paused"：某个工具产生了 pause 事件，等待外部 resume（kind=suspended）
      - "cancelled"：execution interruption（cause=external_kill）
      - "void"：空轮重试用尽（cause=provider_void，kind=failure —— provider 侧账）
      - "failed"：退化复读 / 协议熔断 / 进展熔断 / hook 判失败
    """
    final_text: str
    turns: int
    #: 本次循环的轮次上限。**必须带出来** —— 只给 turns，下游就得拿它跟一个
    #: 它不知道的数字去比，实测没人比（E2E v23 空转三小时）。0 = 无上限/未知。
    max_turns: int = 0
    tool_calls: list[dict] = field(default_factory=list)
    messages: list[LLMMessage] = field(default_factory=list)
    status: str = "completed"
    pause_event: PauseEvent | None = None
    cancel_meta: dict | None = None       # {reason, requested_by, cancelled_at_turn} 当 status='cancelled'
    #: 见类 docstring。空串 = 未盖章（本模块内的构造全部盖章；空串只该出现在
    #: 外部手搓的 LoopResult 上，loop_finished 事件会把它原样亮出来）。
    terminal_cause: str = ""
    terminal_kind: str = ""
    completion_admission: dict | None = None

    def __post_init__(self) -> None:
        if not self.terminal_cause:
            return
        kind, status = _TERMINAL_CAUSES[self.terminal_cause]   # 未登记 → KeyError
        self.terminal_kind = kind
        if self.completion_admission and self.completion_admission.get("disposition") == "allow":
            from core.task_outcome import status_floor
            status = status_floor(self.completion_admission.get("task_outcome"), status)
        if self.status != status:
            raise ValueError(
                f"terminal_cause={self.terminal_cause!r} 按表投影 status 应为 "
                f"{status!r}，但构造传了 {self.status!r} —— cause 是唯一真相源，"
                f"改 status 请改 _TERMINAL_CAUSES，不要在调用点各写各的。")


def _pause_loop(harness, state, messages, llm, call, result, *, turn,
                all_tool_calls, max_turns):
    """One pause boundary for both original dispatch and recovered dispatch."""
    ev_data = result.get("pause_event") or {}
    # 整份带走，不逐个字段手抄。这里原来是七行命名参数，于是每加一个
    # pause 字段就要记得回来补一行 —— 忘了不报错，只是流里悄悄少一块：
    # v0.4.3 漏拷 metadata（auto-approve 无视 reviewer 推荐）、
    # 2026-08-19 漏拷 option_details/offer_id（选项的身份在第一跳就死）。
    pause_event = PauseEvent.from_payload(
        ev_data,
        pending_tool_call_id=call["id"],
        default_node_type=state.node_type,
        default_run_id=state.run_id,
    )
    # 注册到 pause registry（chat.py 用 run_id 找 ctx 恢复）
    ctx_paused = PausedRunContext(
        run_id=state.run_id,
        state=state,
        messages=messages,
        harness=harness,
        llm=llm,
        pending_tool_call_id=pause_event.pending_tool_call_id,
        pause_event=pause_event,
        parent_run_id=state.parent_run_id,
        # parent_tool_call_id 由 run_node 工具在冒泡时填
        parent_tool_call_id=state.hook_state.get("_parent_tool_call_id"),
    )
    register_pause(ctx_paused)
    state.append_transcript(
        "loop_pause", turn=turn,
        question=pause_event.question[:200],
        pending_tool_call_id=pause_event.pending_tool_call_id,
    )
    # v3.1（审计）：pause registry 是进程内存 —— 进程崩溃后等 HITL 的
    # run 无从发现。落一个 pause_pending.json 标记（resume 时删），
    # `hf` / driver 崩溃重启后能列出悬空 pause + 用 messages checkpoint 恢复。
    write_pause_pending(state, pause_event, turn)
    return LoopResult(
        max_turns=max_turns,
        final_text="",
        turns=turn,
        tool_calls=all_tool_calls,
        messages=messages,
        status="paused",
        terminal_cause="pause_event",
        pause_event=pause_event,
    )


async def restore_pause(harness, state, messages, llm):
    """Re-register a persisted pause using its original complete tool receipt."""
    path = state.root / "pause_pending.json"
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("origin") == "runtime_phase":
            from core.node_continuation import restore_parent
            return await restore_parent(harness, state, messages, llm, saved)
        from core.child_dispatch import checkpoint
        from core.conversation_store import unresolved_tool_calls
        cursor = checkpoint(state) or {}
        current = cursor.get("tool_dispatch")
        # Older versions could leave a pause marker after its call had already
        # resumed. The later in-flight dispatch must be reconciled, not answered
        # again. Neither the old question nor its cached pass can authorize it.
        if (current and current != saved.get("pending_tool_call_id")
                and current in unresolved_tool_calls(messages)):
            path.unlink()
            state.append_transcript("stale_pause_retired", pending_tool_call_id=saved.get("pending_tool_call_id"),
                                    current_tool_call_id=current)
            return None
    else:
        # The tool receipt is committed before the pause marker. A process can
        # die between those writes; the saved question still forbids a model wake.
        last_tool = next((m for m in reversed(messages) if m.role == "tool"), None)
        try:
            result = json.loads(last_tool.content) if last_tool is not None else None
        except (ValueError, TypeError):
            return None
        if not isinstance(result, dict) or result.get("status") != "pause":
            return None
        from core.child_dispatch import checkpoint
        saved = {"pending_tool_call_id": last_tool.tool_call_id,
                 "paused_at_turn": (checkpoint(state) or {}).get("turn")
                                   or state.hook_state.get("_current_turn") or 1}
    call_id = saved["pending_tool_call_id"]
    call = next((call for message in reversed(messages) for call in message.tool_calls or []
                 if call.get("id") == call_id), None)
    message = next((message for message in reversed(messages)
                    if message.role == "tool" and message.tool_call_id == call_id), None)
    if call is None or message is None:
        raise ValueError("Paused run has no original call/response checkpoint")
    result = json.loads(message.content)
    if result.get("status") != "pause":
        # The answer/result checkpoint committed before the marker was removed.
        # A stale marker cannot turn a confirmed receipt back into a question.
        path.unlink(missing_ok=True)
        return None
    from core import approvals
    record = (None if result.get("child_run_id")
              else approvals.load(state, result.get("pause_event") or {}))
    if record:
        already_accepted = record["phase"] in {"approved", "executing"}
        if already_accepted:
            path.unlink(missing_ok=True)
            state.append_transcript("loop_resume", pending_tool_call_id=call_id, recovered_approval=True)
        if record["phase"] == "approved":
            try:
                result = await approvals.run_approved(state, record["operation_id"])
            except approvals.ApprovalExpired:
                result = await approvals.renew_expired(state, record["operation_id"])
        elif record["phase"] == "executing":
            result = await approvals.run_approved(state, record["operation_id"])
        elif record["phase"] == "pending":
            result = await approvals.renew_expired(state, record["operation_id"])
        else:
            result = approvals.payload_result(record)
        index = next(i for i, item in enumerate(messages) if item is message)
        messages[index] = LLMMessage(role="tool", name=message.name, tool_call_id=call_id,
                                     content=json.dumps(result, ensure_ascii=False))
        if result.get("status") != "pause":
            from core import research_isolation
            from core.conversation_store import tool_result_is_unconfirmed
            if research_isolation.active(state) and tool_result_is_unconfirmed(result):
                research_isolation.remember(state, call)
                state.append_transcript("tool_result", turn=saved["paused_at_turn"], name=message.name,
                                        tool_call_id=call_id, content=messages[index].content,
                                        approval_resumed=True)
            await _finish_approved_tool_turn(harness, state, messages, call, result,
                                              turn=saved["paused_at_turn"], execution_id=record["operation_id"])
        _persist_messages_checkpoint(state, messages, turn=saved["paused_at_turn"])
        if result.get("status") != "pause":
            path.unlink(missing_ok=True)
            if not already_accepted:
                state.append_transcript("loop_resume", pending_tool_call_id=call_id,
                                        recovered_approval=True)
            from core.node_continuation import continue_node
            return await continue_node(harness, state, messages, llm)
    if result.get("status") != "pause" or not isinstance(result.get("pause_event"), dict):
        raise ValueError("Paused run has no complete original question receipt")
    child_run_id = result.get("child_run_id")
    if child_run_id:
        from core import child_dispatch
        recovered = await child_dispatch.restore_paused_child(state, call_id, child_run_id)
        if isinstance(recovered, dict) and isinstance(recovered.get("result"), dict):
            result = recovered["result"]
            index = next(i for i, item in enumerate(messages)
                         if item.role == "tool" and item.tool_call_id == call_id)
            messages[index] = LLMMessage(role="tool", name=message.name, tool_call_id=call_id,
                                         content=json.dumps(result, ensure_ascii=False))
            _persist_messages_checkpoint(state, messages, turn=saved["paused_at_turn"])
            if result.get("status") != "pause":
                path.unlink(missing_ok=True)
                from core.node_continuation import continue_node
                return await continue_node(harness, state, messages, llm)
    return _pause_loop(harness, state, messages, llm, call, result,
                       turn=saved["paused_at_turn"], all_tool_calls=[], max_turns=harness.max_turns)


def recover_native_terminal(state, messages, *, since_turn):
    """Recover only recorded Core failure facts, never infer a new verdict."""
    path = state.transcript_path
    if not path.is_file():
        return None
    last = None
    causes = {"progress_circuit_break": "progress_circuit_break",
              "read_progress_exhausted": "read_progress_exhausted",
              "protocol_circuit_break": "protocol_circuit_break",
              "degenerate_repetition_break": "degenerate_repetition"}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        cause = causes.get(event.get("event"))
        if event.get("event") == "loop_terminal_requested_by_hook" and event.get("status") == "failed":
            cause = "hook_terminal_failed"
        if event.get("event") == "loop_finished" and event.get("terminal_kind") == "failure":
            candidate = event.get("terminal_cause")
            if candidate in _TERMINAL_CAUSES and _TERMINAL_CAUSES[candidate][0] == TERMINAL_FAILURE:
                cause = candidate
        turn = event.get("turn", event.get("turns"))
        if cause and type(turn) is int and turn >= since_turn:
            last = (cause, turn, event.get("reason"))
    if last is None:
        return None
    cause, turn, reason = last
    return LoopResult(final_text=reason or f"Recovered the recorded Core termination: {cause}. Existing context/source is retained.",
        turns=turn, max_turns=int(state.hook_state.get("_max_turns") or 0), messages=messages,
        status=_TERMINAL_CAUSES[cause][1], terminal_cause=cause)


def _work_yield_matches(row, names, flags):
    result = row.get("result")
    if row["name"] not in names or not isinstance(result, dict) or result.get("status") != "success":
        return False
    flag = flags.get(row["name"], "") if isinstance(flags, dict) else flags
    return not flag or result.get(flag) is True


def _acknowledged_work_yield(state, messages, names, *, start_turn, result_flag=""):
    """Recover an actual successful batch boundary without another model turn."""
    if not names:
        return None
    from core.conversation_store import tool_result_is_unconfirmed, unresolved_tool_calls
    from core import cancellation
    cancellation.check("agent_loop.restored_work_yield")
    if unresolved_tool_calls(messages):
        return None
    terminal = recover_native_terminal(state, messages, since_turn=max(start_turn or 0, int(state.hook_state.get("_current_turn") or 0)))
    if terminal is not None:
        return terminal
    index = next((i for i in range(len(messages) - 1, -1, -1)
                  if messages[i].role == "assistant"), None)
    if index is None or not messages[index].tool_calls:
        return None
    calls = messages[index].tool_calls
    results = {message.tool_call_id: message for message in messages[index + 1:] if message.role == "tool"}
    records = []
    for call in calls:
        result_message = results.get(call["id"])
        if result_message is None:
            return None
        try:
            value = json.loads(result_message.content)
            args = parse_tool_arguments(call["function"].get("arguments"))
        except (ValueError, TypeError):
            return None
        if tool_result_is_unconfirmed(value) or (isinstance(value, dict) and value.get("status") == "pause"):
            return None
        records.append({"name": call["function"]["name"], "args": args, "result": value,
                        "tool_call_id": call["id"], "restored_from_acknowledged_batch": True})
    if not any(_work_yield_matches(row, names, result_flag) for row in records):
        return None
    turn = max(start_turn or 0, int(state.hook_state.get("_current_turn") or 0))
    _persist_messages_checkpoint(state, messages, turn=turn)
    state.append_transcript("node_work_yield", turn=turn, source="restored_actual_batch",
        provider_batch_acknowledged=True, tools=[row["name"] for row in records if row["name"] in names])
    return LoopResult(final_text="", turns=turn, max_turns=int(state.hook_state.get("_max_turns") or 0),
        tool_calls=records, messages=messages, status="suspended", terminal_cause="node_work_yield")


async def run_loop(
    harness: NodeHarness,
    state: State,
    messages: list[LLMMessage],
    llm: LLMClient,
    *, start_turn: int | None = None, yield_after_tools: tuple[str, ...] = (),
    recover_tool_yield: bool = True, yield_result_flag: str | dict[str, str] = "",
) -> LoopResult:
    """run_loop 本体 + 取消收口（#284）。

    绑定"当前 run"，让 `LLMClient.chat` / `tool_registry.execute` 这两个咽喉能
    在取消后拒绝新调用；它们抛出的 RunCancelled 在这里收成正常的 cancelled
    LoopResult —— 取消要能体面收场，不能变成 traceback 冒到顶。
    """
    from core import cancellation as _cancel

    if start_turn is not None and (type(start_turn) is not int or start_turn < 0):
        raise ValueError("A continued Core segment needs a nonnegative actual turn offset")
    if not isinstance(yield_after_tools, (tuple, list)) or any(not isinstance(name, str) or not name for name in yield_after_tools):
        raise ValueError("Work-yield tools must be an explicit runtime sequence of tool names")
    valid_flags = (isinstance(yield_result_flag, str) or
                   (isinstance(yield_result_flag, dict) and all(name in yield_after_tools and isinstance(flag, str)
                    for name, flag in yield_result_flag.items())))
    if type(recover_tool_yield) is not bool or not valid_flags:
        raise ValueError("Work-yield recovery and result flag must have explicit boolean/string types")

    from core import supervision
    with (
        _cancel.bind_run(state),
        supervision.scope(state, messages, llm),
        _summarizer.token_count_scope(),
    ):
        try:
            from core.completion_driver import drive

            async def candidate_loop():
                result = await restore_pause(harness, state, messages, llm)
                if result is not None:
                    return result
                recovered = (_acknowledged_work_yield(state, messages, yield_after_tools,
                    start_turn=start_turn, result_flag=yield_result_flag) if recover_tool_yield else None)
                if recovered is not None:
                    return recovered
                with TurnTiming(state) as timing:
                    return await _run_loop_body(harness, state, messages, llm, timing=timing,
                        start_turn=start_turn, yield_after_tools=yield_after_tools,
                        yield_result_flag=yield_result_flag)

            result = await drive(harness, state, messages, llm, candidate_loop)
            # A stop may arrive during the last generation/tool/hook, after
            # the turn-start check. Admit the result before publishing any
            # loop_finished event, including direct callers without executor.
            if result.status != "cancelled":
                _cancel.check("run_loop.result")
        except (_cancel.RunCancelled, asyncio.CancelledError) as exc:
            if not _cancel.signal_for(state):
                raise
            result = interrupted_result(state, messages, where=getattr(exc, "where", "loop.await"))
        finally:
            if getattr(state, "_scoped_reader", None):
                from core.scoped_review import release
                release(state)
        # 终局盖章（#735）：每一次 run_loop 返回（含 pause 挂起）在此留一条
        # 统一记录 —— 取证从此问一个事件，不用按九个终止路径各翻各的。
        from core.completion import configured
        from core.completion_driver import owned, publish_finished
        if start_turn is not None and isinstance(state.hook_state.get("_node_work_segment"), dict):
            # A real segment ending can commit before its adapter receives the
            # return value. Preserve that actual candidate with its messages.
            state.hook_state["_core_segment_receipt"] = {
                "segment": dict(state.hook_state["_node_work_segment"]), "start_turn": start_turn,
                "result": {key: getattr(result, key) for key in
                    ("final_text", "turns", "tool_calls", "max_turns", "status", "terminal_cause", "terminal_kind", "cancel_meta")}}
            _persist_messages_checkpoint(state, result.messages, turn=result.turns)
        if harness.node_type == "_orchestrator":
            from core.coordinator_turn import record
            from core.continuous_research import note_turn
            record(state, result)
            note_turn(state, result)
        if result.terminal_cause != "node_work_yield" and (not configured(harness) or (not owned(state) and result.status != "suspended")):
            publish_finished(state, result)
        return result


async def _run_loop_body(
    harness: NodeHarness,
    state: State,
    messages: list[LLMMessage],
    llm: LLMClient,
    *, timing: TurnTiming, start_turn: int | None = None, yield_after_tools: tuple[str, ...] = (),
    yield_result_flag: str | dict[str, str] = "",
) -> LoopResult:
    """为单个节点跑一次 LLM 调用工具的循环。

    在以下任一条件下停止：
      - LLM 返回的轮次不再包含 tool_calls（它认为完成了）
      - 达到 max_turns
    """
    tools_for_node = tool_registry.list_tools_for_node(
        harness.node_type, harness.tools, state=state
    )
    from core import supervision
    allowed_tools = set(harness.tools)
    if harness.node_type != "editor" and supervision.enabled(state) and "consult_parent" not in allowed_tools:
        consult = tool_registry.get_tool("consult_parent")
        if consult:
            tools_for_node = [*tools_for_node, consult]
            allowed_tools.add(consult.name)
    from core import callee_policy, coordinator_tools, research_progress

    callee_policy.bind(state, harness)
    tool_schemas = [tool_registry.to_openai_schema(t) for t in tools_for_node]

    coordinator = harness.node_type == "_orchestrator" and "discover_tools" in harness.tools
    if {"run_node", "run_nodes_parallel"} & allowed_tools:
        coordinator_tools.describe_delegations(tool_schemas, state, compact=coordinator)
    if coordinator:
        from core import remote_resources
        # Discovery must reflect this run's filtered schemas, even for a
        # harness narrowed dynamically from the on-disk coordinator.
        state.hook_state["_coordinator_granted_tools"] = [t.name for t in tools_for_node]
        all_schemas = tool_schemas
        bound_resources = await remote_resources.bound_resources(state)
        tool_schemas = coordinator_tools.mounted(all_schemas, state.hook_state.get("_coordinator_tool_groups", ()), bound_resources)

    # v1.4: owner_config 的 subagent override 也通过 state.hook_state 传给 run_node 工具
    # None = 不 override，run_node 走自己 env / 默认
    if harness.subagent_max_depth is not None:
        state.hook_state["_subagent_max_depth_override"] = int(harness.subagent_max_depth)
    if harness.subagent_max_parallel is not None:
        state.hook_state["_subagent_max_parallel_override"] = int(harness.subagent_max_parallel)
    if harness.subagent_child_timeout_s is not None:
        state.hook_state["_subagent_child_timeout_s_override"] = float(harness.subagent_child_timeout_s)

    # v3.3：shell 探查专用模式（harness.shell_probe_only）传给 run_bash 工具。
    # 显式赋值（不是 setdefault）—— orchestrator 的 hook_state 跨消息持久，
    # yaml 改动后下一轮就要生效。
    state.hook_state["_shell_probe_only"] = bool(harness.shell_probe_only)
    state.hook_state["_deliverable_writes"] = bool(harness.deliverable_writes)

    hook_names = resolve_enabled_hook_names(harness)
    hooks = loop_hooks.list_hooks(hook_names)

    if hooks:
        state.append_transcript(
            "loop_start", hooks=[h.name for h in hooks],
            n_tools=len(tool_schemas),
        )

    from core import tool_catalog
    measured_tools = None

    all_tool_calls: list[dict] = []
    # issue #184：provider tool-call 协议故障的两个 per-run 簿记器。
    # repair —— args JSON 崩坏的有界重发（一次成功即清零）。
    # breaker —— 连续协议失败熔断。**不看 max_turns**：实测
    # HARNESS_DEFAULT_MAX_TURNS=0 下空转 ~40 分钟 / ~5300 次失败调用，
    # 把 conversation 灌到 138K token 无法 resume。
    from .tool_call_recovery import (
        MalformedArgsRepair,
        ProtocolFailureBreaker,
        protocol_failure_signature,
    )
    repair = MalformedArgsRepair()
    breaker = ProtocolFailureBreaker()
    # 进展熔断：按"这一轮有没有发生什么"停机，不看工具名单、不看轮数上限。
    from .progress_breaker import ProgressBreaker, calculation_reminder, completed_calculation
    from .progress_breaker import response_signature as progress_response_signature
    from .project_workspace import FINGERPRINT_KEY
    from . import read_progress

    progress = ProgressBreaker()
    # Retries belong to one interrupted step. A later, independent step must
    # not inherit an exhausted retry allowance or a larger output reservation.
    _truncation_retries = 0
    _empty_under_pressure = False
    #: 连续「撞上限 + 零工具调用 + 输出已退化成复读」的轮数。
    #: 与 _truncation_retries 分开数：那个数的是"给了几次机会"，
    #: 这个数的是"确认坏掉了几轮" —— 后者才是停机依据。
    _degenerate_truncations = 0
    memory_repair_attempted = False
    answer_reviewed = None
    # 空轮（回滚重试）的 per-run 计数；任何有产出的一轮清零。
    # 陈旧标记先清：上一次 run_loop 的 _void_turn_final 不许污染本次 status。
    _void_retries = 0
    # context 超限 400 的回滚重试计数（issue #710）—— 与空轮分开数：那边数
    # "provider 什么都没给"，这边数"我们发了装不下的请求"。
    _ctx400_retries = 0
    state.hook_state.pop("_void_turn_final", None)
    # 本轮实际用的输出上限。节点配置的是**默认值**，不是物理上限 —— 撞顶且
    # 一无所出时，重试要抬它（见 _TRUNCATION_BUDGET_FACTOR 的说明）。
    _output_budget = harness.max_output_tokens
    final_result: LoopResult | None = None

    # v3.1（审计 高危#6）：yaml max_turns<=0 不再等于无限 —— 落到框架默认
    # **默认无上限**（2026-08-11，理由见 core/turn_budget.resolve_cap）。
    # 想设：export HARNESS_DEFAULT_MAX_TURNS=<N>。节点 yaml 显式 >0 永远优先。
    # v2.1：请求模式可以收紧轮次预算（定向查证 vs 铺一个领域不该同一个预算）。
    # 模式记在 state 上（run 级状态，跨 pause/resume 存活）。
    from core.turn_budget import loop_bound, resolve_cap

    _mode_turns = harness.max_turns_for(state.hook_state.get("_request_mode"))
    # 上限怎么算只留一处（core/turn_budget.resolve_cap）——判据抄两份就会分叉，
    # 而分叉时两边都不报错。
    _turn_cap = resolve_cap(mode_turns=_mode_turns,
                            env_default=os.environ.get("HARNESS_DEFAULT_MAX_TURNS"))
    _max_turns = loop_bound(_turn_cap)

    # #734：初始 messages 全文入日志（此后每一条变动各自留痕，见 digest_messages）
    _seed_bytes, _seed_digest = digest_messages(messages)
    state.append_transcript(
        "loop_seed", n_messages=len(messages),
        seed_bytes=_seed_bytes, seed_digest=_seed_digest,
        messages=[msg_to_jsonable(m) for m in messages])

    from core.completion_driver import turn_offset
    from core.blockers import delegated_blocker

    def apply_direction(turn):
        decision = supervision.pending(state)
        if not decision:
            return None
        reason = decision["answer"]["reason"]
        if decision["action"] == "continue":
            _inject_notice(state, messages, turn=turn, source="delegation_guidance",
                           text="原委托及权限不变。委托方的判断和建议如下。\n" + reason)
        elif decision["action"] == "adjust":
            _inject_notice(state, messages, turn=turn, source="delegation_adjusted",
                           text="委托方调整了下一步。原权限及用户约束继续有效。\n" + reason)
        _persist_messages_checkpoint(state, messages, turn=turn)
        supervision.acknowledge(state, decision)
        if decision["action"] == "return":
            return LoopResult(final_text=reason, turns=turn, max_turns=_max_turns,
                              tool_calls=all_tool_calls, messages=messages, status="incomplete",
                              terminal_cause="delegation_recalled")
        return None

    from core import research_isolation
    child_idle_batches = 0
    first_turn = max(turn_offset(state), start_turn or 0) + 1
    for turn in range(first_turn, _max_turns + 1):
        # Resuming an approved tool finishes its owner hooks before the next
        # model turn. Honor a terminal owner result through this same exit.
        final_result = _hook_terminal_result(
            harness, state, messages, state.hook_state.get("_current_turn", turn), all_tool_calls)
        if final_result is not None:
            break
        # 咽喉拦截（#284）发生在**轮中**（工具派发/模型请求那一刻），它拿不到
        # 这里的 turn 变量 —— 记一份，好让 cancel_meta 照旧带上 cancelled_at_turn
        # （run_node 的现场打印在读它）。
        timing.begin(turn)
        state.hook_state["_current_turn"] = turn
        # 上限也要记：`_current_turn` 早就在了，但没有上限，
        # "还剩几轮"这个问题在框架里就无处可答（见 core/turn_budget.py）。
        # 记**真实上限**（0 = 无上限），不是 range 用的哨兵 ——
        # 记哨兵的话，无上限的 run 会被提示层当成"还剩 10 亿轮"。
        state.hook_state["_max_turns"] = _turn_cap
        # 本 session 的用户原话 —— 宪法写入的**防伪依据**。
        # 用户立的铁律权威来自说话那一刻，所以要能立即落盘；但正因为它权威，
        # 模型不能替用户发明。`memory_write` 会核对引文逐字出现在这里面。
        # 采在轮循环咽喉处：工具执行发生在轮内，此时这份已是最新。
        # ⚠️ 必须排掉 framework-notice。框架注入的提示为了不被模型复述，
        # 走的是 **role="user"** 的信封（`_as_framework_notices`，PR#462）。
        # 信封正文里明写「不是用户发言」，但**结构上它就是一条 user 消息** ——
        # 于是任何问"用户说了什么"的消费者都会把它当成用户原话。
        # 在这一处后果最重：这份是宪法的**防伪依据**，`memory_write` 拿它逐字
        # 核对引文。混进框架提示 = 模型可以"引用"一条框架自动提示，把它
        # 洗成用户亲口立下的铁律。判别器 `is_framework_notice` 早就有了，
        # 只是没人在这里接上（机制在场，路径没接）。
        state.hook_state["_user_utterances"] = [
            m.content for m in messages
            if getattr(m, "role", "") == "user"
            and (m.content or "").strip()
            and m.origin == "caller"  # unknown legacy provenance is retained, not certified as human speech
        ]
        ctx = loop_hooks.HookContext(
            harness=harness, state=state, messages=messages, turn=turn,
        )

        from core.cancellation import check
        check("loop.turn_start")
        science = getattr(state, "science_goal", None)
        if science and science.halted:
            return LoopResult(
                final_text=science.data["reason"], turns=turn - 1, max_turns=_max_turns,
                messages=messages, status="incomplete", terminal_cause="science_goal_paused",
            )
        from core.research_deadline import closing, ResearchTimeExpired
        if closing(state):
            raise ResearchTimeExpired()
        from core.workspace_runtime import refresh_context
        timing.switch("workspace")
        refresh_context(state, messages)
        timing.switch("other")

        # A child can finish while the user is still talking to the scheduler.
        # Take the completed dialogue/tool results before the next model call.
        from core.session_inbox import wait_for_interjection

        await wait_for_interjection(state)

        if state.node_type == "_orchestrator" and (state.hook_state.get("_study_returned")
                                                   or state.hook_state.get("_review_returns")):
            from core.result_review import present
            present(state, messages)

        if state.hook_state.get("_scoped_evidence_reviews"):
            from core.scoped_review import advance
            advance(state, llm, messages)

        # A restart must reattach the selected physical job before another
        # model turn. Submission and ordinary status queries remain nonblocking.
        from core import job_wait

        recovery_checkpoint = None
        selected_wait = None
        reconcile = turn == 1 or (turn == first_turn and bool(getattr(state, "_research_holds", None)))
        if reconcile:
            research_isolation.restore_pending(state, messages, turn=turn)
            try:
                recovery_checkpoint = json.loads(_checkpoint_path(state).read_text())
            except (OSError, ValueError):
                pass
            selected_wait = job_wait.load(state)
            from core.conversation_store import dispatch_anchors
            state._tool_dispatches = dispatch_anchors(recovery_checkpoint)
            from core import child_dispatch
            await child_dispatch.resume_background(state)
        await job_wait.resume(state, messages, turn=turn)
        if reconcile:
            from core.conversation_store import (
                UnconfirmedToolOutcome,
                reconcile_reentrant_calls,
                restore_recorded_tool_results,
                retire_undispatched_calls,
                unresolved_tool_calls,
            )

            restore_recorded_tool_results(state, messages, turn=turn,
                                          checkpoint=recovery_checkpoint)
            retired = retire_undispatched_calls(
                state, messages, checkpoint=recovery_checkpoint, selected_wait=selected_wait,
                turn=turn,
            )
            recovered_pause = await reconcile_reentrant_calls(state, messages, turn=turn)
            if recovered_pause:
                return _pause_loop(
                    harness, state, messages, llm, recovered_pause["call"], recovered_pause["result"],
                    turn=turn, all_tool_calls=all_tool_calls, max_turns=_max_turns,
                )
            unresolved = unresolved_tool_calls(messages)
            unresolved.update(research_isolation.held_names(state))
            unresolved.update(child_dispatch.unconfirmed_background(state))
            state.hook_state["_unconfirmed_tool_calls"] = unresolved
            if unresolved:
                state.append_transcript("tool_outcome_unconfirmed", calls=unresolved,
                                        do_not_resubmit=True)
                if harness.node_type != "_orchestrator":
                    if research_isolation.active(state):
                        _persist_messages_checkpoint(state, messages, turn=turn)
                    raise UnconfirmedToolOutcome("Original child action still needs reconciliation")
                _inject_notice(state, messages, turn=turn, source="tool_outcome_unconfirmed",
                    text="以下原动作的结果尚未确认：" + json.dumps(unresolved, ensure_ascii=False)
                    + ("。" + research_isolation.NOTICE if research_isolation.active(state) else
                       "。可以回答用户和调用只读工具核查；执行入口会阻止新的副作用动作，"
                       "不要重新提交或宣称原动作已经失败。"))
            if retired:
                _persist_messages_checkpoint(state, messages, turn=turn)

        # Recovery may have reattached an interrupted wait with an outstanding directive.
        if final_result := apply_direction(turn):
            break

        if blocked := delegated_blocker(state):
            state.append_transcript("prerequisite_unavailable", blocker_id=blocked["blocker_id"])
            return LoopResult(final_text=blocked["summary"], turns=turn - 1, max_turns=_max_turns,
                              tool_calls=all_tool_calls, messages=messages, status="incomplete",
                              terminal_cause="unattended_blocker")

        # ── (-0.5) 外部 injected_messages 注入 ────────────────────────
        # 写法：上层 / 主 harness 用 `inject_into_node` 工具往本 run 的
        # state.hook_state['injected_messages'] 追加 {content, source} 字典；
        # 下一轮 turn 开始就被消费为 system 消息加进 messages，下次 LLM 调用就能看到。
        #
        # 注意：role=system + content 即 caller 传进来的字面内容 —— 框架不再
        # 二次包装。caller 责任：传"权威指令"形态的 content（命令式语气、
        # 明确 action）。chat.py 里 orchestrator 已经做了这步包装；run_node.py
        # 调试模式由 _fake_orchestrator_handle_interrupt 做包装。
        injected = state.hook_state.pop("injected_messages", None) or []
        if injected:
            _notice_texts: list[str] = []
            for item in injected:
                content = item.get("content") or ""
                source = item.get("source") or "external"
                if not content.strip():
                    continue
                _txt = f"📨 调度器中途注入（source={source}, turn {turn}）：\n{content}"
                if item.get("user_message_id") and item.get("user_text"):
                    message_id = item["user_message_id"]
                    delivered = state.hook_state.setdefault("delivered_research_messages", {})
                    delivered[message_id] = {
                        "dispatch_id": state.parent_dispatch_id, "text": item["user_text"],
                        "delivered_at": item.get("injected_at", ""),
                    }
                    _txt += f"\n用户原话 [{message_id}]：{item['user_text']}"
                _notice_texts.append(_txt)
                messages.append(framework_notice(_txt))
                if item.get("pending_input_id"):
                    state.append_transcript("inbox_item_consumed", message_id=item["pending_input_id"])
            state.append_transcript(
                "user_message_injected", turn=turn,
                count=len(injected),
                previews=[(item.get("content") or "")[:200] for item in injected],
                sources=[item.get("source") or "external" for item in injected],
                # #734：重建请求要的是**实际 append 的文本**，preview 不够
                notice_texts=_notice_texts,
            )

        # ── (-0.3) token 软预算提醒（不硬停）──────────────────────────────
        # 演进史：审计 高危#6 要求"零成本熔断" → v3.1 加了累计 tokens_used ≥
        # 1.5×limit 硬停。v10/v10b dogfood 实测暴露两个误杀：
        #   (1) orchestrator 计数器是全项目 rollup（executor 把子节点 tokens_used
        #       累加回父），套 per-node 预算 → 整个项目 turn 5 被误杀。
        #   (2) 熔断卡的是**累计花费**，会误杀"很多便宜轮次"的合法重活：experiment
        #       跑 4 个 LAMMPS + 解析，21 轮 × 42k = 900k 累计，context 全程健康没
        #       滚雪球，却在"科学算完就差 save_artifact 落盘"那步被 1.5×limit 掐死。
        # 根因：**累计 tokens_used 不是"跑飞"的正确信号**。真正的跑飞边界是
        #   max_turns（轮数上限，拦死循环）+ summarizer（单轮 context 上限，拦
        #   雪球），两者已把总花费 bound 在 ~max_turns × max_context。累计预算只
        #   该**软提醒**"花得多了、若接近完成请收尾"，不该杀合法重活。
        # 所以：token 预算改为 warn-only（一次），移除累计硬停；硬边界交给 max_turns。
        _tl = int(getattr(state, "tokens_limit", 0) or 0)
        if state.node_type == "_orchestrator":
            _tl = 0    # 协调者计数是全项目 rollup，不适用 per-node 预算
        if _tl > 0 and state.tokens_used >= _tl and not state.hook_state.get("_budget_warned"):
            state.hook_state["_budget_warned"] = True
            _inject_notice(
                state, messages, turn=turn, source="budget_soft_warn",
                text=(
                    f"💡 token 花费已达软预算（{state.tokens_used:,}/{_tl:,}）。若接近"
                    f"完成请尽快 save_artifact 落盘收尾；确有必要的重活（如跑仿真、"
                    f"解析大日志）可继续 —— 轮数上限 max_turns 是硬边界，不会硬停在这。"
                ))
            state.append_transcript(
                "budget_soft_warn", turn=turn,
                tokens_used=state.tokens_used, tokens_limit=_tl,
            )

        from .llm import bind_model_request, model_request_identity
        request_llm = await bind_model_request(llm)
        _summarizer.bind_context_model(state, request_llm)
        # ── 轮事务边界（E2E-5a 空响应发散循环的根因修复）────────────────────
        # 不变量：**失败的转移不许提交状态**。一轮什么也没产出（无工具调用、
        # 无正文），messages 必须逐字节回到本轮开始前 —— 否则重试不是"相同的
        # 一次尝试"而是"更难的一次"（hook 重灌 + 空 assistant 追加，实测每轮
        # +2118 token 单调发散，症状是上下文太大、重试却把上下文做得更大）。
        # 先保留轮初视图；若后续整理提交了投影，再将回滚点更新到该投影。
        _turn_rollback_messages = list(messages)
        _turn_rollback_len = len(messages)

        # ── (1) on_turn_start hooks 注入 ─────────────────────────────
        if state.node_type in {"_orchestrator", "analysis"}:
            from core.research_iteration import present as present_research
            present_research(state, messages, turn=turn, first=turn == first_turn)
        pre_msgs = await loop_hooks.run_on_turn_start(hooks, ctx)
        if pre_msgs:
            for m in pre_msgs:
                messages.append(m)
            state.append_transcript(
                "hook_injection", turn=turn, phase="on_turn_start",
                count=len(pre_msgs),
                previews=[(m.content or "")[:200] for m in pre_msgs],
                roles=[m.role for m in pre_msgs],
                contents=[m.content or "" for m in pre_msgs],   # #734 全文
                messages=[msg_to_jsonable(m) for m in pre_msgs],
            )
        # A restored, acknowledged tool batch can already own a terminal result.
        # Honor the owner's hook before starting a new provider request.
        final_result = _hook_terminal_result(harness, state, messages, turn, all_tool_calls)
        if final_result is not None:
            break

        # A turn-start hook can change the editing phase and the available tools.
        # Freeze one request view before budgeting, paging and provider dispatch.
        if coordinator:
            if state.hook_state.pop("_refresh_resource_bindings", False):
                bound_resources = await remote_resources.bound_resources(state)
            refreshed = coordinator_tools.mounted(
                all_schemas, state.hook_state.get("_coordinator_tool_groups", ()), bound_resources
            )
            if refreshed != tool_schemas:
                tool_schemas = refreshed
        request_tools = tool_schemas
        if harness.node_type in {"analysis", "writing"}:
            request_tools = [
                t for t in tool_schemas if t["function"]["name"] != "publish_reader_copy"
            ]
        editor = state.hook_state.get("reader_edit_target") or {}
        if editor.get("started") and editor.get("response_is_document"):
            request_tools = [
                t for t in tool_schemas if t["function"]["name"] in editor["editor_tools"]
            ]
        intervention = False
        if turn == first_turn and harness.node_type == "_orchestrator":
            selected = research_progress.recovery_tools(state, request_tools)
            intervention = selected is not request_tools
            request_tools = selected
        request_tools = tool_catalog.project(harness, state, request_tools)
        if request_tools != measured_tools:
            tool_catalog.measure(state, request_tools)
            measured_tools = request_tools

        timing.switch("context")
        # Evict older tool views. Their receipts remain available by range.
        from .tool_result_view import page_byte_limit, project_tool_results
        if (_wv := _ctx_view.get(state)) is not None:
            tool_view = project_tool_results(harness, state, messages, output_tokens=_output_budget)
            _ws_budget = _summarizer.derived_tool_budget_bytes(
                harness, state, tool_view, output_tokens=_output_budget)
            _dropped = _wv.enforce_budget(messages, max_bytes=_ws_budget,
                                          protect_turn_ge=turn - 1, rendered=tool_view)
            if _dropped:
                render_context_change(state, messages, _wv.apply(messages),
                                      turn=turn, source="working_set_eviction")
                state.append_transcript(
                    "working_set_evicted", turn=turn, count=_dropped,
                    budget_bytes=_ws_budget, **_wv.stats(),
                )

        from .context_lifecycle import prepare_request_client, project_long_request, refocus_history
        if state.hook_state.pop("_refocus_after_stall", False):
            refocus_history(harness, state, messages, turn=turn, reason="stalled_revision",
                            output_tokens=_output_budget)
        request_llm, compacted = await prepare_request_client(
            harness, state, messages, llm, turn=turn, output_tokens=_output_budget)
        if compacted:
            _turn_rollback_messages = list(messages)
            _turn_rollback_len = len(messages)
        model_binding = model_request_identity(request_llm)
        if model_binding != state.hook_state.get("model_binding"):
            state.append_transcript("model_binding_applied", turn=turn, model_binding=model_binding)
            state.hook_state["model_binding"] = model_binding

        # ── (1.5) 发送前不变量：这份请求必须装得下 ──────────────────────
        # 渲染出的 context ≤ 窗口是本框架的可证性质，不是撞上 400 再救的火。
        # 压缩和模型绑定都可能改变实际预算。发送前重新度量，还超就收缩
        # 本轮输出预算，仍然不够 = 非工具
        # 部分独自超窗（真实数据里极罕见）——那是结构性放不下，明确失败，
        # 绝不发出一个注定 400 的请求（issue #710）。
        _send_output_budget = _output_budget
        tool_view = project_tool_results(harness, state, messages, output_tokens=_send_output_budget)
        _eff, _window, _over, _cap_known = _summarizer.presend_overflow(
            harness, state, tool_view, output_tokens=_send_output_budget)
        _gate_reproject = _over > 0
        if _gate_reproject:
            if (_wv := _ctx_view.get(state)) is not None:
                _budget2 = _summarizer.derived_tool_budget_bytes(
                    harness, state, tool_view, output_tokens=_send_output_budget)
                _dropped2 = _wv.enforce_budget(messages, max_bytes=_budget2,
                                               protect_turn_ge=turn - 1, rendered=tool_view)
                if _dropped2:
                    render_context_change(state, messages, _wv.apply(messages),
                                      turn=turn, source="working_set_eviction")
            _eff, _window, _over, _cap_known = _summarizer.presend_overflow(
                harness, state, project_tool_results(harness, state, messages,
                                                      output_tokens=_send_output_budget),
                output_tokens=_send_output_budget)
            if _over > 0 and _send_output_budget - _over >= _MIN_OUTPUT_TOKENS:
                _send_output_budget -= _over
                _over = 0
            state.append_transcript(
                "presend_gate", turn=turn, effective_prompt=_eff,
                window=_window, over=max(0, _over),
                output_budget=_send_output_budget, cap_known=_cap_known,
            )
            # 拒发权只来自权威观测：provider 亲口说过的硬上限。配置窗口是
            # summarizer 触发参考，超了它只做尽力而为的驱逐/收缩后**放行**——
            # 真装不下的话 400 处理器会拿到权威数字，下一轮闸就有拒发权了。
            if _over > 0 and _cap_known:
                # 不发。非工具部分独自超窗 —— 驱逐与收缩输出都救不了。
                # 明确失败、指名框架侧成因，好过发一个注定 400 的请求让
                # 网关替我们把 run 杀了、报错还指着 provider（issue #710）。
                render_context_change(state, messages, _turn_rollback_messages,
                                      turn=turn, source="presend_rollback")
                _msg = (
                    f"⛔ context 装不下：有效 prompt ≈{_eff} tokens ≥ 窗口 {_window}"
                    f"（输出预算已收缩到下限仍差 {_over} tokens）。"
                    "必须保留的指令、当前状态或未确认动作仍超过输入预算。"
                    "原始历史已保留；请调整模型窗口、输出预留或输入，框架不会丢弃这些约束。"
                )
                log.error("%s", _msg)
                final_result = LoopResult(
                    max_turns=_max_turns, turns=turn,
                    tool_calls=all_tool_calls, messages=messages,
                    status="failed", final_text=_msg,
                )
                break

        # Keep full canonical state through compaction and the last LRU pass.
        # Only now may an owner remove a proven duplicate from its own slot in
        # a disposable request view. The checkpoint/rollback view stays full.
        # The gate has already rendered this exact view unless it had to
        # evict receipts or change the output allowance.
        if _gate_reproject:
            tool_view = project_tool_results(
                harness, state, messages, output_tokens=_send_output_budget)
        request_ctx = replace(ctx, messages=tool_view)
        _request_messages = loop_hooks.place_background_snapshots(
            hooks, loop_hooks.project_final_request(hooks, request_ctx))
        _request_messages = project_long_request(
            harness, state, _request_messages, output_tokens=_send_output_budget)
        _req_bytes, _req_digest = digest_messages(_request_messages)
        if _request_messages is not messages:
            try:
                state.append_transcript(
                    "final_request_projection", turn=turn, request_only=True,
                    canonical_digest=digest_messages(messages)[1],
                    request_digest=_req_digest,
                    splices=[{"start": i, "delete": 1, "messages": [msg_to_jsonable(after)]}
                             for i, (before, after) in reversed(list(enumerate(zip(messages, _request_messages))))
                             if before != after],
                )
            except Exception:
                # The model must only see a view that can be reconstructed.
                if tool_view is not messages:
                    raise
                _request_messages = messages
                _req_bytes, _req_digest = digest_messages(messages)
        from .context_lifecycle import RequestContext
        _request_context = RequestContext.measure(harness, state, _request_messages,
                                                  output_tokens=_send_output_budget)
        _local_prompt_est = _request_context.message_tokens
        timing.switch("other")
        # ── (2) LLM 调用 ────────────────────────────────────────────
        state.append_transcript(
            "llm_request", turn=turn, n_messages=len(_request_messages),
            request_bytes=_req_bytes, request_digest=_req_digest,
            n_tools=len(request_tools or []), model_binding=model_binding)
        # The transport may stream before the coordinator knows whether this
        # is a tool call, an answer, or a draft. Only buffer this request's
        # public preview. Neither the shared client nor its binding is changed.
        preview = None
        answer_check = False
        if coordinator and not answer_reviewed and turn < _max_turns and not intervention:
            from core import coordinator_answer
            answer_check = coordinator_answer.can_read_back(state, _request_messages)
            if answer_check and getattr(request_llm, "stream_display", None):
                send_preview, preview = request_llm.stream_display, []
                request_llm = copy.copy(request_llm)
                request_llm.stream_display = preview.append
        try:
            timing.switch("model")
            response = await request_llm.chat(
                _request_messages,
                tools=request_tools or None,
                **({"require_action": True} if intervention and type(request_llm) is LLMClient else {}),
                max_tokens=_send_output_budget,
                temperature=harness.temperature,
                timeout=harness.llm_timeout_s,        # v1.4: owner_config 可 override（None = 用 LLMClient default）
                max_retries=harness.llm_max_retries,  # v2.x: owner_config 可 override transient 错重试次数
            )
            timing.switch("other")
        except (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError) as exc:
            # Bind to this generation boundary. A disconnect inside a tool may
            # have an unknown side effect and carries no such observation.
            exc.interrupted_model_request = {"run_id": state.run_id, "turn": turn,
                                             "request_digest": _req_digest}
            raise
        except LLMHTTPError as _http_exc:
            timing.switch("other")
            # context 超限 400 是**框架自己的估算错了**的权威证据，不是节点故障。
            # 服务端在报错正文里给了真实数字（窗口、实收 input tokens）——
            # 喂给校准（观测比只升不降），回滚本轮，下一轮的触发/预算/发送闸
            # 全部按修正后的尺重算。有界重试：估算修正后仍然连撞 = 结构性问题，
            # 把原始异常抛给上层归因（provider failure attribution 原样生效）。
            _ctx_info = context_overflow_numbers(_http_exc)
            if _ctx_info is None or _ctx400_retries >= _CTX400_MAX_RETRIES:
                raise
            _ctx400_retries += 1
            _server_window, _server_input = _ctx_info
            if _server_input:
                _summarizer.note_observed_prompt_tokens(
                    state,
                    local_estimate=_local_prompt_est
                    + int(state.hook_state.get("_tool_schema_tokens") or 0),
                    server_prompt_tokens=_server_input,
                )
            if _server_window:
                # provider 宣称的是**硬上限**（input+output ≤ 此值）——写进
                # 硬上限键，别写解码退化键：两种语义，见 summarizer 注释。
                _old_cap = state.hook_state.get(_summarizer.PROVIDER_HARD_CAP_KEY)
                _new_cap = (min(int(_old_cap), _server_window)
                            if _old_cap else _server_window)
                state.hook_state[_summarizer.PROVIDER_HARD_CAP_KEY] = _new_cap
            render_context_change(state, messages, _turn_rollback_messages,
                                  turn=turn, source="context_overflow_rollback")
            state.append_transcript(
                "context_overflow_rolled_back", turn=turn,
                attempt=_ctx400_retries, max_attempts=_CTX400_MAX_RETRIES,
                server_window=_server_window, server_input_tokens=_server_input,
                local_estimate=_local_prompt_est,
            )
            state.append_transcript(
                "turn_transition", turn=turn, reason="context_overflow_rolled_back")
            continue
        from core.continuity_memory import observe_model

        read_back = coordinator_answer.read_back(response, _request_messages) if answer_check else ""
        if preview and not read_back:
            for delta in preview:
                send_preview(delta)
        observe_model(state, response)
        # Provider IDs are opaque aliases. They cannot close a different,
        # still-unconfirmed call, including another call in this same response.
        from uuid import uuid4

        from core.conversation_store import unresolved_tool_calls
        delivered = read_progress.acknowledge(state, _request_messages, turn=turn)
        occupied_ids = set(unresolved_tool_calls(messages)) | set(research_isolation.held_names(state))
        for call in response.tool_calls or []:
            original_id = call.get("id")
            if original_id in occupied_ids:
                call["id"] = "call_" + uuid4().hex
                state.append_transcript("tool_call_id_normalized", provider_id=original_id,
                                        tool_call_id=call["id"], turn=turn)
            occupied_ids.add(call.get("id"))
        state.append_transcript(
            "llm_response", turn=turn, model_binding=getattr(response, "model_binding", None),
            **({"answer_draft": True} if read_back else {}),
            finish_reason=response.finish_reason,
            # 模型这一轮写的话要**完整**记下来。它是用户唯一能看懂"它现在在干嘛、
            # 为什么突然换方向"的东西 —— UI 上那一串工具名回答不了这个问题。
            #
            # 原来只存 `content_preview=[:500]`：硬截断且不留标记，于是"完整的
            # 500 字"和"被砍掉一半"从此分不开，信息在源头就没了，下游怎么修都
            # 找不回来。截断是**展示层**的决定，截容易，还原不可能。
            #
            # `content_preview` 保留原样不动：`nodes/experiment/tools/watch_run.py`
            # 在读它，那是节点 owner 的代码。两个字段在同一条语句里由同一个值
            # 派生，不会各自演化 —— `content` 是权威，preview 只是老读者的入口。
            content=response.content,  # preserve None versus "" for exact request replay
            content_preview=(response.content or "")[:500],
            tool_calls=[_tc_brief(tc) for tc in response.tool_calls],
            # #734：args_preview 截 200 字重建不出 assistant 消息；全文另给一列，
            # 老读者的 tool_calls 形状不动
            tool_calls_full=response.tool_calls,
            reasoning_content=response.reasoning_content,
            usage=response.usage,
            transport_timing=getattr(response, "transport_timing", None),
        )
        # provider 异常与框架为它做的恢复，落成结构化事实（issue #501）。
        # 此前这些只进 log：一次 E2E 里 orchestrator 出现 92 次空 SSE，
        # transcript 上一条记录都没有 —— 报告人只能去翻服务器日志数出来，
        # 而"这一轮为什么没有任何产出"恰恰是排查的第一个问题。
        _recovery = getattr(response, "provider_recovery", None)
        if isinstance(_recovery, dict) and _recovery:
            state.append_transcript(
                "llm_provider_recovery", turn=turn, **_recovery)
            if _recovery.get("still_empty") or _recovery.get("reason") == "no_choices":
                # 回退之后仍然什么都没有 = provider 侧故障，不是节点做不出来。
                # 打标给 executor 的失败分类器，
                # 让这次 run 归 infra 账、可被机械重派，而不是记成节点卡死。
                state.hook_state["_provider_void_response"] = turn
        if isinstance(response.usage, dict):
            state.tokens_used += int(response.usage.get("total_tokens") or 0)
            # 每次调用记一行成本 / 缓存账。旁路观测：内部已吞异常，绝不打断主流程。
            # 缓存读占比是"前缀稳不稳定"的唯一判据 —— 没有它，prompt 组装的改动
            # 做完无法证明有效，退化时也无法定位。
            try:
                from core import cost_ledger

                cost_ledger.record(
                    project_root=getattr(state, "project_root", None),
                    run_id=getattr(state, "run_id", None),
                    node_type=harness.node_type,
                    provider=cost_ledger.provider_label(
                        getattr(request_llm, "base_url", None)
                    ),
                    model=getattr(request_llm, "model", None),
                    usage=response.usage,
                    turn=turn,
                )
            except Exception:
                pass
            # v3.4 context 真校准（其二）：用服务端权威 prompt_tokens 校准本地估算。
            # 本地估 = should_compress 的 est(压缩后取 after_est) + hook 注入 +
            # tool schema tokens；近期观测喂给同模型作用域的双向校准。
            _summarizer.note_observed_prompt_tokens(
                state,
                local_estimate=_local_prompt_est
                + int(state.hook_state.get("_tool_schema_tokens") or 0),
                server_prompt_tokens=int(response.usage.get("prompt_tokens") or 0),
            )
            # 容量后验的对称清除：在 ≥ 观测上限的 prompt 上拿到**有产出**的响应，
            # 证明当时的空响应是 provider 瞬态而非容量 → 信念恢复为配置值。
            # 瞬态故障不会永久压低窗口。
            if response.tool_calls or (response.content or "").strip():
                _pt = int(response.usage.get("prompt_tokens") or 0)
                _ceiling = state.hook_state.get(_summarizer.OBSERVED_CEILING_KEY)
                if _ceiling and _pt >= int(_ceiling):
                    state.hook_state.pop(_summarizer.OBSERVED_CEILING_KEY, None)
                    state.append_transcript(
                        "context_ceiling_cleared", turn=turn,
                        prompt_tokens=_pt, cleared_ceiling=int(_ceiling),
                    )

        # ── 这一次请求把窗口占到了哪里（给人看的那份）──────────────────────
        # 界面从这条事件读取上下文用量和压缩阈值。放在
        # 校准更新**之后**：服务端刚报的 prompt_tokens 已经喂进观测比，报告里
        # 的 effective 与下一轮 should_compress 用的是同一个系数。
        # 量实际发送视图；canonical messages 保留完整来源槽供恢复与下轮压缩。
        # 旁路观测：报告算不出来只记 warning，不能让一轮因为一条展示事件死掉。
        try:
            state.append_transcript(
                "context_window", turn=turn, request_digest=_req_digest,
                **_summarizer.context_window_report(
                    harness, state, _request_messages,
                    request=_request_context,
                    server_prompt_tokens=(
                        response.usage.get("prompt_tokens")
                        if isinstance(response.usage, dict) else None
                    ),
                ),
            )
        except Exception:
            log.warning("turn %d 的 context_window 报告没算出来", turn, exc_info=True)

        # finish_reason='length' = 撞到 max_output_tokens 被砍。回复 / tool args
        # 半截 → 用户视角看到"回答没说完"。打 warning + 写 transcript event
        # 让 dogfood 能直接 grep 而不是肉眼盯。
        empty_limit = (response.finish_reason == "length" and not response.tool_calls
                       and not (response.content or "").strip())
        if not empty_limit:
            _empty_under_pressure = False
        if response.finish_reason != "length":
            _degenerate_truncations = 0
        if response.finish_reason == "length":
            log.warning(
                "turn %d 输出被截断，请求上限 %d（node=%s）。",
                turn, _send_output_budget, harness.node_type,
            )
            _usage = response.usage or {}
            from core.progress_breaker import is_degenerate_repetition
            details = _usage.get("completion_tokens_details")
            reasoning_tokens = (
                details.get("reasoning_tokens") if isinstance(details, dict) else None
            )
            if type(reasoning_tokens) is not int:
                reasoning_tokens = _usage.get("reasoning_tokens")
            # Only an aggregate signal. Never show internal text to the caller
            # or treat a repetitive reasoning trace as a terminal verdict.
            reasoning_repetitive = empty_limit and is_degenerate_repetition(
                response.reasoning_content)
            state.append_transcript(
                "llm_truncated", turn=turn,
                max_output_tokens=_send_output_budget,
                configured_max_output_tokens=harness.max_output_tokens,
                completion_tokens=_usage.get("completion_tokens"),
                reasoning_tokens=reasoning_tokens,
                reasoning_repetitive=reasoning_repetitive,
                prompt_tokens=_usage.get("prompt_tokens"),
                provider_output_counts=getattr(response, "provider_output_counts", None),
                # 这两个是判断"这一轮到底有没有产出"的依据 —— 全 0 说明预算
                # 烧光却什么也没吐出来，那才是需要抬预算的场景。
                content_chars=len(response.content or ""),
                n_tool_calls=len(response.tool_calls or []),
            )

            # ── issue #223：截断恢复（原来只记事件就往下走）────────────────
            # jicq 实测：experiment 节点第 9 轮把 hook 注入的内部控制状态
            # （plan_reminder / last_build / engineering_control …）复读到
            # 16384 token 上限被砍，`tool_calls` 因此为空 → 下面的
            # "if not response.tool_calls" 把它当成"模型决定收工"，节点直接
            # incomplete 结束。一整轮上限的 token 花在吐内部状态上，真正的
            # 下一步动作从未发生，而框架只留了一条 warning。
            #
            # 修：截断 + 无 tool_calls = **未完成的一轮**，不是终止信号。
            # 注入一条强约束（只准回一个工具调用或一句极短结论）后重试，
            # 有界（_TRUNCATION_RETRIES）；用尽仍截断才往下走终止路径。
            # ── 退化复读 ≠ 内容写不下（2026-08-17 实测）──────────────────
            # 上面那套恢复是为"模型真的需要更多空间"设计的，所以它**抬预算**。
            # 但同一个 finish=length 还有另一个成因：模型退化成复读，把预算烧
            # 到底也吐不出一个工具调用。对这一类抬预算是火上浇油 ——
            # 实测 literature 节点：turn8 吐 16,384 复读被截断 → 恢复把上限抬到
            # 32,768 → turn9 吐满 32,768 复读 → turn10 再吐 11,105。三轮 6 万
            # 输出 token、零产物，而且**框架自己把伤害翻了一倍**。
            #
            # 两者靠尾部压缩比分得开（判据取自 67 条真实长输出，见
            # progress_breaker 里的实测分布）：复读的尾部压缩比 ≤0.05，正常
            # 收尾的 ≥0.17。
            from core.progress_breaker import (
                should_not_raise_budget,
                tail_repetition_ratio,
            )
            _tail_ratio = tail_repetition_ratio(response.content)
            _degenerate = (not response.tool_calls
                           and is_degenerate_repetition(response.content))
            if _degenerate:
                _degenerate_truncations += 1
            else:
                _degenerate_truncations = 0

            # 连续两轮确认退化 = 再给机会也是同一个结果，而每一轮都是满预算。
            # 停机而不是继续退避：这不是瞬态抖动，是这次推理已经进了吸引子。
            if _degenerate_truncations >= 2:
                state.append_transcript(
                    "degenerate_repetition_break", turn=turn,
                    consecutive=_degenerate_truncations,
                    tail_ratio=round(_tail_ratio, 4),
                    completion_tokens=_usage.get("completion_tokens"),
                    output_budget=_send_output_budget,
                )
                log.error(
                    "⛔ turn %d 连续 %d 轮输出退化成复读（尾部压缩比 %.4f）。停机。",
                    turn, _degenerate_truncations, _tail_ratio,
                )
                final_result = LoopResult(
                    max_turns=_max_turns, turns=turn,
                    tool_calls=all_tool_calls, messages=messages, status="failed",
                    terminal_cause="degenerate_repetition",
                    final_text=(
                        f"⛔ 输出退化熔断：连续 {_degenerate_truncations} 轮，模型把整个输出预算"
                        f"（{_send_output_budget} token）烧在复读上，且一个工具调用都没发出"
                        f"（尾部压缩比 {_tail_ratio:.4f}，正常收尾 ≥0.17）。\n"
                        f"再给预算只会得到更长的复读 —— 实测抬到 32,768 就吐满 32,768。停机。\n"
                        f"典型成因：上下文长度把这个推理后端推过了它的稳定区间"
                        f"（实测一次：检索结果一次性把上下文从 2.4 万顶到 6.9 万，下一轮即崩）。"
                        f"换后端、或让上游把大块结果先落盘、只把摘要进上下文。"
                    ),
                )
                break

            if not response.tool_calls and _truncation_retries < _TRUNCATION_RETRIES:
                _truncation_retries += 1
                # **带上机械增量**：只改提示词等于用同样的输入再问一遍。
                _prev_budget = _output_budget
                # 但只在"内容写不下"时才加。已经在复读了还加预算，等于花钱
                # 买更长的复读（实测 16,384 → 32,768 就是这么来的）。
                # Small prompts may genuinely need more reasoning tokens. After
                # a large or reduced prompt, avoid funding the same empty retry.
                if reasoning_repetitive:
                    log.warning("turn %d 推理输出高度重复，收窄历史并保留当前输出额度", turn)
                elif empty_limit and _empty_under_pressure:
                    log.warning("turn %d 连续截断且没有可见输出，保留现有预算", turn)
                elif should_not_raise_budget(response.content):
                    log.warning(
                        "turn %d 输出尾部压缩比 %.4f（疑似复读）—— 不抬输出预算。",
                        turn, _tail_ratio,
                    )
                else:
                    _output_budget = min(int(_output_budget * _TRUNCATION_BUDGET_FACTOR),
                                         _TRUNCATION_BUDGET_CEILING)
                _inject_notice(state, messages, turn=turn,
                               source="truncation_recovery",
                               text=(
                        f"上一轮输出撞到 token 上限（{_send_output_budget}）被截断，"
                        "未发出工具调用。\n"
                        + ("未收到可见正文。保留已确认的操作，从当前状态做一个可验证的小步骤。\n\n"
                           if empty_limit else "请压缩本轮输出，优先解决一个具体问题。\n\n") +
                        "**不要复述**上面注入过的计划/状态/提醒文本（plan_reminder、"
                        "build 状态、engineering_control 之类是给你看的控制信息，"
                        "不是要你输出的内容），复述它们只会再次撞上限。\n\n"
                        f"这一轮只做一件事（第 {_truncation_retries}/"
                        f"{_TRUNCATION_RETRIES} 次机会）：\n"
                        "  • 要么**只**发出一个工具调用（参数尽量精简）；\n"
                        "  • 要么用不超过 100 字说明你卡在哪、需要什么才能继续。\n"
                        "禁止长篇复盘。"
                    ))
                reduced = (empty_limit or _degenerate) and refocus_history(
                    harness, state, messages, turn=turn, output_tokens=_output_budget,
                    reason="zero_output_truncation" if empty_limit else "repeated_output")
                _empty_under_pressure = empty_limit and (
                    reduced or _local_prompt_est >= _send_output_budget
                )
                state.append_transcript(
                    "llm_truncation_recovery_injected", turn=turn,
                    attempt=_truncation_retries, max_attempts=_TRUNCATION_RETRIES,
                    budget_before=_prev_budget, budget_after=_output_budget,
                    empty_limit=empty_limit, history_reduced=reduced,
                )
                state.append_transcript(
                    "turn_transition", turn=turn, reason="truncation_recovery")
                continue      # 不消耗终止路径，重来一轮

            if not response.tool_calls:
                state.append_transcript(
                    "llm_truncation_recovery_exhausted", turn=turn,
                    attempts=_truncation_retries,
                )
                # A cut-off generation is not a stop. Preserve any fragment as
                # incomplete evidence, without admitting it as a finished answer.
                final_result = LoopResult(
                    final_text=response.content or "", turns=turn, max_turns=_max_turns,
                    messages=messages, tool_calls=all_tool_calls, status="incomplete",
                    terminal_cause="output_limit",
                )
                break

        # ── (3) on_llm_response hooks（观察）──────────────────────────
        # v3.1（审计）：observe-only 从 docstring 约定升级为机制 —— hook 默认
        # 收到 deepcopy 只读副本，改了不影响真实流程。迁移期豁免节点
        # （framework_exemptions.yaml: hook_mutable_response）仍收原对象。
        if hooks:
            from shared.lib.exemptions import hook_response_mutable
            if hook_response_mutable(harness.node_type):
                await loop_hooks.run_on_llm_response(hooks, ctx, response)
            else:
                try:
                    _hook_view = copy.deepcopy(response)
                except Exception:
                    _hook_view = response
                await loop_hooks.run_on_llm_response(hooks, ctx, _hook_view)

        # 追加 assistant 轮次
        # reasoning_content：DeepSeek V4 family / o1 等 reasoning model 返回的
        # 思考链，下一轮请求必须原样回传给 API（API 强制）。
        messages.append(LLMMessage(
            role="assistant",
            content=response.content,
            tool_calls=response.tool_calls or None,
            reasoning_content=response.reasoning_content,
        ))

        if read_back:
            _inject_notice(state, messages, turn=turn, source="answer_readback", text=read_back)
            answer_reviewed = messages[-1].content
            state.append_transcript("turn_transition", turn=turn, reason="answer_readback")
            continue

        if answer_reviewed:
            coordinator_answer.release_draft(state, messages, answer_reviewed, turn)

        if (editor.get("response_is_document") and not response.tool_calls and response.finish_reason == "stop"
                and (response.content or "").strip()):
            # Publishing a document is a write, independent of the one-use
            # scientific self-check gate and its history on a resumed run.
            if editor.pop("verify_table_claims", False):
                editor["checking_sources"] = True
                editor["editor_tools"].append("publish_reader_copy")
                from core.llm import framework_notice as reader_notice
                messages.append(reader_notice(
                    "Check the proposed document against the supplied original evidence before publishing. "
                    "Recompute each reported comparison relative to its named baseline. Verify the denominator, "
                    "units, sign and population or period. If a subgroup reverses the main result, retain the "
                    "subgroup, direction and meaningful magnitude beside that result. Keep explicitly requested "
                    "technical terms. Call publish_reader_copy with the complete text for the reader. Editorial comments belong outside its content."
                ))
                state.append_transcript("turn_transition", turn=turn, reason="reader_source_check", document=editor["path"])
                _persist_messages_checkpoint(state, messages, turn=turn)
                continue
            if editor.get("checking_sources"):
                from core.llm import framework_notice as reader_notice
                if not editor.get("publication_reminder"):
                    editor["publication_reminder"] = True
                    state.append_transcript("turn_transition", turn=turn, reason="reader_publication_requested")
                    messages.append(reader_notice("Save the reader's document using publish_reader_copy(content=...)."))
                    _persist_messages_checkpoint(state, messages, turn=turn)
                    continue
                final_result = LoopResult(turns=turn, max_turns=_max_turns, messages=messages,
                    tool_calls=all_tool_calls, final_text="The source-checked copy was not submitted.",
                    status="failed", terminal_cause="hook_terminal_failed")
                break
            from shared.tools.document_sources import publish_reader_copy
            published = await publish_reader_copy(state, response.content)
            if published["status"] == "revise" and editor.get("revisions", 0) < 2:
                from core.llm import framework_notice as reader_notice
                editor["revisions"] = editor.get("revisions", 0) + 1
                messages.append(reader_notice(published["error"]))
                state.append_transcript("turn_transition", turn=turn, reason="reader_revision_requested")
                _persist_messages_checkpoint(state, messages, turn=turn)
                continue
            success = published["status"] == "success"
            final_result = LoopResult(turns=turn, max_turns=_max_turns, messages=messages, tool_calls=all_tool_calls,
                final_text=response.content if success else published["error"],
                status="completed" if success else "failed",
                terminal_cause="hook_terminal_completed" if success else "hook_terminal_failed")
            break

        # A provider can ignore required tool choice. Keep its actual response
        # intact and record any independent check as a separate host action.
        batch_calls = response.tool_calls
        scheduled = None
        if (coordinator and research_progress.needs_action(state)
                and not editor.get("started") and not state.hook_state.get("injected_messages")
                and (not batch_calls or intervention) and research_progress.idle_response(response)):
            scheduled = research_progress.independent_check(state, tool_schemas)
            if scheduled:
                batch_calls = [*(batch_calls or ()), scheduled]

        # LLM 不再调工具 → loop 结束
        if not batch_calls:
            final_text = response.content or ""

            # A supported JSON contract is checked against the actual result,
            # including the one-turn exception. Keep this retry local to the run.
            if coordinator and final_text.strip():
                from core.memory_contract import final_output_issue
                issue = final_output_issue(state, final_text, repairing=memory_repair_attempted)
                if issue:
                    if not memory_repair_attempted and turn < _max_turns:
                        memory_repair_attempted = True
                        _inject_notice(state, messages, turn=turn, source="memory_output", text=issue)
                        state.append_transcript("turn_transition", turn=turn, reason="memory_output_repair")
                        continue
                    final_result = LoopResult(
                        max_turns=_max_turns, final_text=issue, turns=turn,
                        tool_calls=all_tool_calls, messages=messages, status="incomplete",
                        terminal_cause="memory_output_violation")
                    break

            if coordinator and state.hook_state.get("_research_followup"):
                from core.research_followup import before_finish, outstanding_work
                if notice := before_finish(state):
                    if notice == "incomplete" or turn >= _max_turns:
                        detail = outstanding_work(state)
                        state.hook_state["_unattended_stop"] = detail
                        final_result = LoopResult(
                            max_turns=_max_turns, final_text=final_text or detail, turns=turn,
                            tool_calls=all_tool_calls, messages=messages, status="incomplete",
                            terminal_cause="research_unresolved")
                        break
                    _inject_notice(state, messages, turn=turn, source="research_followup", text=notice)
                    state.append_transcript("turn_transition", turn=turn, reason="research_followup")
                    continue

            # ── 收尾闸（v2.1）─────────────────────────────────────────────
            # 节点声明的强制自检必须**真的跑过**才准收尾。实测（E2E 2026-08-07）：
            # hypothesis 的 prompt 里"结束前必须 validate_analysis_outputs()"
            # 写了三遍（工作流第 11 步 / rules / QC 描述），agent 全程 56 次工具
            # 调用一次没调，最后一轮还在建 claim 就收工了；on_end hook 补跑校验
            # 时 loop 已结束，两项失败无法补救 → 整个 run incomplete，下游
            # reviewer 又白跑 40 轮。prompt 里的"必须"不是机制。
            # 闸只放一次（放行后置位），避免与模型拉锯。
            if final_text.strip() and not state.hook_state.get("_finish_gate_used"):
                _gate_msgs = await loop_hooks.run_on_before_finish(hooks, ctx)
                if _gate_msgs:
                    state.hook_state["_finish_gate_used"] = True
                    state.append_transcript(
                        "finish_gate_blocked",
                        turn=turn,
                        n_messages=len(_gate_msgs),
                        roles=[m.role for m in _gate_msgs],
                        contents=[m.content or "" for m in _gate_msgs],  # #734
                    )
                    messages.extend(_gate_msgs)
                    state.append_transcript(
                        "turn_transition", turn=turn, reason="finish_gate_blocked")
                    continue

            # ── 空轮：无工具调用 + 无正文 = 这一轮**没有发生** ────────────────
            # 事务语义：回滚到轮初快照（撤掉 hook 重灌 + 空 assistant 追加），
            # 使重试是真正相同的一次尝试 —— 上下文驻定，不发散，且几乎全命中
            # provider 缓存。两条恢复路径在此机械分叉：
            #   容量问题：空响应观测压低有效窗口 → 下一轮 should_compress 触发
            #             → 请求变小 → 立即重试（不等，因为这是不同的一次尝试）
            #   瞬态故障：上下文本来就不大 → 压缩不会触发 → 退避等待后原样重放
            #             （等待就是对"世界会变"的正确动作）
            # 有界（_VOID_RETRY_DELAYS 用尽）后走原终止路径，节点 run 由 executor
            # 归 infra 账、机械重派；continuous orchestrator 由 chat 层无限驻定重放。
            # finish=length 的零产出豁免：那条腿有自己的机械增量恢复（抬输出预算，
            # issue #223/#256）——同一症状两套重试叠加只会把预算修复推迟 10 分钟。
            if not final_text.strip() and response.finish_reason != "length":
                _usage = response.usage or {}
                _pt = int(_usage.get("prompt_tokens") or 0)
                _ct = _usage.get("completion_tokens")
                # 容量证据只采信真解码退化（completion≈0）。markup 泄漏 /
                # 有产出被清空的场景，模型明明生成了 token，不是容量问题。
                #
                # "这算不算真退化"**已经有唯一答案**：`LLMResponse.leak_kind`
                # （core.llm._classify_leak_kind：completion≤3 判 'empty' =
                # 退化，>3 判 'markup' = 后端把 markup 当文本返回）。这里原来
                # 无视它、另用一个 `_ct <= 8` 的阈值重判一遍 —— 同一个问题两个
                # 真相源，在 3 < ct ≤ 8 这段分叉，而分叉时两边都不报错。
                #
                # 2026-08-17 实测（积算 deepseek-v4-pro，literature 节点）：
                # turn 1 是 markup 泄漏、completion=7，被这个阈值收成"容量证据"
                # → ceiling 钉死在 21335（配置窗口 120000 的 1/6）→ 框架据此
                # 压缩 + 建议轮换 session → 模型读到"你已到上下文极限"，于是
                # 写了张交接便条就不干活了 → 5 次空轮重试（退避累计约 10 分钟）
                # → run incomplete、零交付。一次后端解析抖动，被放大成整轮报废。
                # ⚠️ 一个数据点不是天花板（2026-08-25 实测，session 2220d882）。
                #
                # 调度器交完终稿（completion=818，带 CONTINUOUS_STATUS: complete）
                # 5 秒后返回了一个 **1 token** 的响应。上面这条判据当场把
                # ceiling 钉在 prompt_tokens=132850 —— 而 configured_window 是
                # **256000**，离窗口还差一半。天花板一钉，`should_compress` 立刻
                # 成立（will_compress=true / wait_s=0），prompt 压到 63521，模型
                # 再睁眼时自己刚交付的那份报告已经被摘要掉了，于是**又写了一遍**，
                # 而且同一张图给出了另一个路径。用户看到两大段近乎重复的终稿。
                #
                # 上面那段注释记的是同一个坑的第一种形状（markup 泄漏），当时的
                # 护栏是 `_leak_kind != "markup"` —— 按**长什么样**划边界。这次
                # leak_kind 是 null：一个真的很短的回复。形状不在名单里，护栏就
                # 不在场（[[feedback_guardrails_must_scan_not_list]]）。
                #
                # 判据改成问"这条证据够不够格"：连续第二次空轮才算容量观测。
                # 一次短回复最常见的意思是模型没话说了 —— 尤其紧跟在一份完整
                # 终稿后面。真的撞到容量上限时它不会只出现一次。
                #
                # 覆盖不到的：provider 每次都在同一个 prompt 尺寸上退化且只退化
                # 一次。那种情况第二次空轮照样会把 ceiling 钉上，代价是多一轮
                # 重放 —— 比把窗口砍半便宜得多。
                _leak_kind = getattr(response, "leak_kind", None)
                if (_pt > 0 and isinstance(_ct, int) and _void_retries >= 1
                        and _ct <= _VOID_COMPLETION_MAX and _leak_kind != "markup"):
                    _old = state.hook_state.get(_summarizer.OBSERVED_CEILING_KEY)
                    _new_ceiling = min(int(_old), _pt) if _old else _pt
                    if _new_ceiling != _old:
                        state.hook_state[_summarizer.OBSERVED_CEILING_KEY] = _new_ceiling
                        state.append_transcript(
                            "context_ceiling_observed", turn=turn,
                            prompt_tokens=_pt, ceiling=_new_ceiling,
                            configured_window=harness.max_context_tokens,
                        )
                if _void_retries < len(_VOID_RETRY_DELAYS):
                    _wait_s = _VOID_RETRY_DELAYS[_void_retries]
                    _void_retries += 1
                    _removed = len(messages) - _turn_rollback_len
                    render_context_change(state, messages, _turn_rollback_messages,
                                          turn=turn, source="void_turn_rollback")
                    _will_compress, _retry_est = _summarizer.should_compress(
                        harness, messages, turn + 1, state=state,
                        output_tokens=_output_budget)
                    if _will_compress:
                        # A trigger is only a request to compact. Protected
                        # inputs may make reduction impossible; retrying that
                        # identical request immediately would bypass backoff.
                        _retry_messages = await _summarizer.run_summarizer(
                            harness, state, messages, llm, turn, _retry_est,
                            output_tokens=_output_budget)
                        render_context_change(state, messages, _retry_messages,
                                              turn=turn, source="void_turn_compaction")
                        _will_compress = _summarizer.estimate_tokens(messages) < _retry_est
                    state.append_transcript(
                        "void_turn_rolled_back", turn=turn,
                        attempt=_void_retries, max_attempts=len(_VOID_RETRY_DELAYS),
                        removed_messages=_removed,
                        prompt_tokens=_pt, completion_tokens=_ct,
                        leak_kind=getattr(response, "leak_kind", None),
                        will_compress=_will_compress,
                        wait_s=0 if _will_compress else _wait_s,
                    )
                    state.append_transcript(
                        "turn_transition", turn=turn, reason="void_turn_rolled_back")
                    if not _will_compress:
                        await _void_backoff_sleep(state, _wait_s)
                    continue
                # 重试用尽：回滚仍然生效（不把失败提交进历史），亮出结构化标记
                # 供上层消费（executor 失败分类 / chat continuous 驻定重放）。
                render_context_change(state, messages, _turn_rollback_messages,
                                      turn=turn, source="void_turn_final_rollback")
                state.hook_state["_void_turn_final"] = {
                    "turn": turn, "retries": _void_retries,
                    "prompt_tokens": _pt, "completion_tokens": _ct,
                    "leak_kind": getattr(response, "leak_kind", None),
                }

            # provider tool-call 协议泄漏且重请求后仍没恢复出正文/调用
            # （content 只剩 markup 碎片）—— 已被 tool_call_recovery 清成空。
            # 别把空/残渣当最终回答，给一句明确说明（backend 兼容性问题，非模型没话说）。
            if getattr(response, "protocol_leak", False) and not final_text.strip():
                # leak_kind 区分两种根因（jicq 2026-07-24 实测：completion=1 的近乎
                # 空响应被误报成 markup leak，把人往"查 endpoint 解析配置"带偏，实为
                # 大上下文退化）。两种都重试过了仍没恢复，但归因/给的下一步不同。
                _kind = getattr(response, "leak_kind", None)
                _ct = (response.usage or {}).get("completion_tokens")
                _pt = (response.usage or {}).get("prompt_tokens")
                if _kind == "empty":
                    final_text = (
                        "[近乎空响应] 模型本轮几乎没有生成内容"
                        f"（completion_tokens={_ct}，prompt_tokens={_pt}），重试后仍如此。"
                        "常见于大上下文下模型解码退化，不是后端解析配置问题、也不是模型无话可说。"
                        "请重试；若在大 prompt 下持续出现，优先压上下文"
                        "（检查 handoff/summary 是否生效、是否有 hook 在灌历史）。"
                    )
                else:
                    final_text = (
                        "[provider tool-call 协议错误] 模型本轮尝试调用工具，但当前 LLM "
                        "后端把 tool-call markup 当普通文本返回、未结构化，重试后仍未恢复。"
                        "这是后端兼容性问题（见 core/tool_call_recovery.py），不是模型无话可说。"
                        "请重试；若持续出现，检查该 endpoint 的 tool-call 解析配置。"
                    )
                state.append_transcript(
                    "provider_protocol_leak_surfaced", turn=turn,
                    leak_kind=_kind, completion_tokens=_ct, prompt_tokens=_pt)
            final_result = LoopResult(
                max_turns=_max_turns,
                final_text=final_text,
                turns=turn,
                tool_calls=all_tool_calls,
                messages=messages,
                status=("void" if state.hook_state.get("_void_turn_final") else
                        "incomplete" if getattr(response, "protocol_leak", False) else "completed"),
                terminal_cause=("provider_void" if state.hook_state.get("_void_turn_final") else
                                "provider_protocol" if getattr(response, "protocol_leak", False) else "model_finished"),
            )
            break

        # ── (4) 调度每个 tool call ────────────────────────────────────
        _void_retries = 0            # 有产出的一轮 → 空轮计数清零
        recovered_action = False
        ctx.tool_call_records = []   # 本 turn 的工具调用记录（给 on_turn_end 用）
        _malformed_this_turn: list[str] = []   # #184：本 turn args 崩坏的工具名
        paused_at_call: dict | None = None  # 设为非 None 时 = 本 turn 触发了 pause
        # ── (4a) 安全前缀并行预执行（#736）——记账仍走下面的串行循环 ──────
        # Intent precedes effects. A crash before a result checkpoint is an
        # unknown outcome, never permission for the model to resubmit a call.
        dispatch_note = (response.content or "").strip() if coordinator else ""
        if dispatch_note and scheduled is None:
            # A result may already have been explained before a read, well
            # before the next dispatch. Keep this in the same checkpoint.
            from core.coordinator_update import explain
            await explain(state, messages, request_llm, turn,
                          call=batch_calls[0], spoken=dispatch_note)
        _persist_messages_checkpoint(state, messages, turn=turn)
        workspace_before_tools = state.hook_state.get(FINGERPRINT_KEY)
        deferred = None
        from .tool_request import ToolRequest
        binding_for_tools = getattr(type(request_llm), "tool_request_binding", None)
        tool_request = ToolRequest(binding_for_tools(request_llm) if binding_for_tools else None)
        # On a recovery request do not pre-execute a disallowed polling call.
        timing.switch("tools")
        _pre_executed = {} if intervention else await _pre_execute_safe_prefix(
            state, harness, batch_calls, turn=turn, tool_request=tool_request)
        timing.switch("other")
        # A completed parallel prefix is one read-only operation. Publish all
        # its receipts and lookup entries together before any serial dispatch.
        batch_succeeded = all(
            item.get("result", {}).get("status") == "success" for item in _pre_executed.values()
        )
        for call in batch_calls:
            from core.naming import canonical_tool_name

            if call is scheduled:
                check("research.independent_check")
                if closing(state):
                    raise ResearchTimeExpired()
                # Only append the framework call after closing all genuine
                # provider tool messages. Recovery can now bind to its own ID.
                _inject_notice(state, messages, turn=turn, source="research_independent_check",
                               text="多轮未获得新材料，调度器在原授权范围内安排一次独立的本地复核。")
                messages.append(LLMMessage(role="assistant", origin="framework", content=None,
                                           tool_calls=[scheduled]))
                state.append_transcript("research_independent_check", turn=turn, call=scheduled)

            tool_name = canonical_tool_name(call["function"]["name"])
            raw_args = call["function"].get("arguments")
            precomputed = _pre_executed.pop(call["id"], None)
            reused_read_content = None
            try:
                args = parse_tool_arguments(raw_args)
            except ValueError as e:
                # issue #184：args JSON 崩坏是一条**独立**的 provider 协议故障路径
                # （tool_call 结构上存在、但参数反序列化失败）。实测：glm 干完 14
                # 轮审稿、编好 7.7KB critique，最后 save_artifact 的 args JSON 非法
                # → review_critique 交不上 → run incomplete；模型收到裸报错
                # "column 7711" 无从定位，下一轮直接空手 stop，不自我纠正。
                # 现在回喂**带断点原文摘录 + 可执行 hint** 的结构化反馈，并有界重发。
                args = {}
                _executed_for_real = False
                result = repair.feedback(
                    tool_name=tool_name, raw_args=raw_args, error=e)
                _malformed_this_turn.append(tool_name)
            else:
                repair.note_success(tool_name)      # 一次成功即清零
                if deferred is None and tool_name in allowed_tools:
                    deferred = await supervision.before_action(state, tool_name, args)
                    if (deferred is None and coordinator and tool_name in {"write_file", "edit_file"}
                            and not supervision.pending(state, blocking_only=True)):
                        from core.research_alignment import before_write

                        deferred = await before_write(state, request_llm, tool_name, args)
                if deferred is not None:
                    _executed_for_real = False
                    result = deferred
                elif supervision.pending(state, blocking_only=True):
                    _executed_for_real = False
                    result = {"status": "deferred", "executed": False,
                              "note": "Caller changed this assignment. Reassess before further work."}
                elif intervention and research_progress.defer_poll(tool_name, args):
                    _executed_for_real = False
                    result = dict(status="deferred", executed=False, reason="research_action_required",
                                  note="重复等待没有产生新材料。改做一次独立核查、检索或推导，原作业继续受管。")
                elif tool_name not in allowed_tools:
                    _executed_for_real = False
                    result = {
                        "status": "error",
                        "error": f"工具 {tool_name!r} 不在本节点的白名单内。",
                    }
                else:
                    dispatch_update = nullcontext()
                    if coordinator and tool_name in {"run_node", "run_nodes_parallel"}:
                        from core.coordinator_update import during_dispatch

                        # A second serial call now has a receipt the original
                        # reply could not see. Parallel jobs share a single call.
                        if scheduled is None and not dispatch_note:
                            dispatch_update = during_dispatch(state, messages, request_llm, turn, call=call)
                        dispatch_note = ""
                    state.append_transcript("tool_call", turn=turn, name=tool_name, args=args)
                    _emit_progress(state, tool_name, args)   # P1-8：live 进度
                    # Archive visibility does not decide if a read already executed.
                    _view = _ctx_view.get(state)
                    _looping = _view is None or _view.is_live(tool_name, args)
                    _cached = _tool_cache.lookup(state, tool_name, args,
                                                 is_live=_looping, delivered=delivered)
                    _executed_for_real = _cached is None
                    if _cached is not None:
                        result = _cached
                        if (_cached.get("already_in_context") and _view is not None
                                and tool_name != "read_tool_result"):
                            reused_read_content = _view.live_read_content(tool_name, args, messages, call["id"])
                            page_limit = page_byte_limit(harness, state)
                            if (reused_read_content is not None
                                    and len(reused_read_content.encode()) > page_limit):
                                reused_read_content = None
                            if reused_read_content is not None:
                                result = json.loads(reused_read_content)
                        state.append_transcript(
                            "tool_call_cache_hit", turn=turn, name=tool_name,
                            repeat_count=_cached.get("repeat_count"),
                            reused_exact_read=reused_read_content is not None,
                            escalated=(_cached.get("status") == "error"),
                        )
                        state.tool_calls_made += 1
                    else:
                        if precomputed is not None and "exception" in precomputed:
                            raise precomputed["exception"]     # 串行语义：异常在自己的槽位抛
                        if precomputed is not None:
                            # 预执行段已真跑过（只读工具）；这里只消费结果。
                            # 不设 _current_tool_call_id_being_executed：那是给
                            # run_node 嵌套级联用的，纯读工具不嵌套。
                            result = precomputed["result"]
                            read_revision = precomputed["revision"]
                        else:
                            # 给嵌套调用（run_node）看见当前父级的 tool_call_id —— cascade resume 用
                            state.hook_state["_current_tool_call_id_being_executed"] = call["id"]
                            try:
                                read_revision = _tool_cache.read_revision(state, tool_name, args)
                                _persist_messages_checkpoint(state, messages, turn=turn)
                                from core.conversation_store import UnconfirmedToolOutcome
                                try:
                                    async with dispatch_update:
                                        child = tool_name in {"run_node", "run_nodes_parallel"}
                                        timing.switch("child" if child else "tools")
                                        try:
                                            result = await tool_request.execute(
                                                tool_name, state, args)
                                        finally:
                                            timing.switch("other")
                                except UnconfirmedToolOutcome:
                                    if not research_isolation.active(state):
                                        raise
                                    from core import cancellation
                                    cancellation.check("tool.reconciliation")
                                    result = dict(status="unknown", outcome="unknown", do_not_resubmit=True,
                                                  safe_to_retry=False, error_code="unconfirmed_tool_outcome")
                            finally:
                                state.hook_state.pop("_current_tool_call_id_being_executed", None)
                        state.tool_calls_made += 1
                        # 返回值可能挂了"你已经这样失败过 N 次"的提示 —— 必须替换
                        # 原 result，否则那条事实就没送到模型面前（v3.4）。
                        result = _tool_cache.store(
                            state, tool_name, args, result, turn=turn, revision=read_revision)
                        supervision.remember_failure(state, tool_name, args, result)

            # tool_result 消息正文（即便是 pause，也写一条让 LLM message 序列
            # 合法；resume 时把这条的 content 替换成 user 的真实回答）。
            # 先算：事件和 messages 必须共用同一份序列化（#734 —— 记的就是
            # append 的那份，不是另一次近似）。
            receipt = LLMMessage(
                role="tool", tool_call_id=call["id"], name=tool_name,
                content=(reused_read_content if reused_read_content is not None
                         else json.dumps(result, ensure_ascii=False, default=str)),
            )
            _tool_content = receipt.content
            state.append_transcript(
                "tool_result", turn=turn, name=tool_name, result_preview=_brief(result),
                tool_call_id=call["id"], content=_tool_content,
                **_execution_facts(tool_name, result),
            )
            record = {"name": tool_name, "args": args, "result": result,
                      "execution_id": f"{call['id']}:{getattr(state, '_tool_dispatches', {}).get(call['id'], '')}"}
            all_tool_calls.append(record)
            ctx.tool_call_records.append(record)
            if (_truncation_retries and _executed_for_real and tool_name != "write_scratchpad"
                    and isinstance(result, dict) and result.get("status") == "success"):
                reads, repeats = read_progress.read_counts(state, [record], delivered)
                # A bare status, a directory listing or a cached pointer does
                # not show that the interrupted work actually resumed.
                new_evidence = result.get("_source_observations") or (
                    result.get("historical")
                    and (result.get("content") or result.get("record_page")))
                if reads:
                    recovered_action |= bool(new_evidence) and not repeats
                elif len(result) > 1:
                    recovered_action = True
            messages.append(receipt)
            # 登记进工作集：原文落 run log（权威、永不编辑），同 key 的旧副本
            # **立刻**变墓碑。所以"读一百次"和"读一次"占一样的 context ——
            # 控体积不再需要任何"惩罚重复"的机制。
            #
            # Exact cached producer bytes become the new live copy. A cache
            # directive or pointer has no power to evict the original result.
            if reused_read_content is not None:
                _view.move_live_read(tool_name, args, call["id"])
                messages[:] = _view.apply(messages)
            elif _executed_for_real and (_view := _ctx_view.get(state)) is not None:
                _view.note_result(
                    tool_name=tool_name, args=args, tool_call_id=call["id"],
                    content=_tool_content, turn=turn,
                    replayable=_tool_cache.is_cacheable(tool_name),
                    ok=not (isinstance(result, dict)
                            and result.get("status") in ("error", "failed")),
                )
                _tool_cache.attach_receipt(
                    state, tool_name, args, _view.entries[call["id"]].get("result_ref"))
                messages[:] = _view.apply(messages)
            # Fence the next call in this same response, before the next checkpoint or dispatch.
            from core.conversation_store import tool_result_is_unconfirmed, UnconfirmedToolOutcome
            unknown = research_isolation.active(state) and tool_result_is_unconfirmed(result)
            if unknown:
                research_isolation.remember(state, call)
            if getattr(state, "_research_holds", None):
                # A duplicate request can evict the prior receipt from the working set.
                research_isolation.restore_pending(state, messages, turn=turn)
            # Each tool_result is already journalled. Never cross a pause,
            # unresolved effect or a call outside the pre-executed prefix.
            if (batch_succeeded and precomputed and _pre_executed
                    and _executed_for_real and not tool_result_is_unconfirmed(result)):
                continue
            _persist_messages_checkpoint(state, messages, turn=turn)
            job_wait.acknowledge(state)
            if unknown and harness.node_type != "_orchestrator":
                # The parent retains this exact child and can schedule unrelated work.
                raise UnconfirmedToolOutcome("Child action needs reconciliation")

            # ── pause 检测 ────────────────────────────────────────────
            # 任何工具返回 status=="pause" → 中断本 turn 剩余 tool_calls，unwind
            if isinstance(result, dict) and result.get("status") == "pause":
                paused_at_call = {"call": call, "result": result}
                break

        # 触发了 pause → 不跑 on_turn_end，直接 unwind
        if paused_at_call:
            # v3.1（审计 高危#5）：单 turn 多 tool_calls 中途 pause 时，给剩余
            # **未执行**的 call 各补一条合成 tool 消息 —— 否则 assistant 消息里
            # 的 tool_calls 与 tool 消息不配对，resume 后 API 必撞 400。
            _paused_id = paused_at_call["call"]["id"]
            _seen_paused = False
            for _c in batch_calls:
                if _c["id"] == _paused_id:
                    _seen_paused = True
                    continue
                if _seen_paused:
                    messages.append(LLMMessage(
                        role="tool",
                        tool_call_id=_c["id"],
                        name=_c["function"]["name"],
                        content=json.dumps({
                            "status": "deferred",
                            "note": "本 turn 因 pause 中断，该调用未执行；"
                                    "resume 后如仍需要请重新调用。",
                        }, ensure_ascii=False),
                    ))
            return _pause_loop(
                harness, state, messages, llm, paused_at_call["call"], paused_at_call["result"],
                turn=turn, all_tool_calls=all_tool_calls, max_turns=_max_turns,
            )

        if recovered_action:
            state.append_transcript("llm_truncation_recovered", turn=turn,
                                    attempts=_truncation_retries)
            _truncation_retries = 0
            _output_budget = harness.max_output_tokens
            _empty_under_pressure = False
            render_context_change(
                state, messages, [m for m in messages if m.context_slot != "truncation_recovery"],
                turn=turn, source="truncation_recovered")

        # All tool protocol pairs are closed before a recall can take effect.
        if final_result := apply_direction(turn):
            break
        # ── (4.5) 协议失败熔断（issue #184）─────────────────────────────
        # 这里就是 ~5300 次空烧的真实路径：args 崩坏 → tool_calls 非空 →
        # 循环照常继续 → 无限重复，且 max_turns=0 时没有任何东西拦得住。
        # 按**连续失败次数**熔断，与轮数上限无关。has_tool_calls 必须显式传
        # True —— 本分支是"确实调了工具"的一轮，漏传会被误判成 blank_stop。
        _decision = breaker.record(protocol_failure_signature(
            has_tool_calls=True, malformed_args_tools=_malformed_this_turn,
        ))
        if _decision.should_abort:
            state.append_transcript(
                "protocol_circuit_break", turn=turn,
                signature=_decision.signature, streak=_decision.streak,
                any_streak=_decision.any_streak,
            )
            final_result = LoopResult(
                max_turns=_max_turns,
                final_text=_decision.diagnosis, turns=turn,
                tool_calls=all_tool_calls, messages=messages, status="failed",
                terminal_cause="protocol_circuit_break",
            )
            break
        if _decision.should_warn:
            _inject_notice(state, messages, turn=turn,
                           source="protocol_breaker_warn",
                           text=_decision.diagnosis)

        # ── (5) on_turn_end hooks 注入 ────────────────────────────────
        ctx.delivered_reads = delivered or ()
        post_msgs = await loop_hooks.run_on_turn_end(hooks, ctx)
        if post_msgs:
            for m in post_msgs:
                messages.append(m)
            state.append_transcript(
                "hook_injection", turn=turn, phase="on_turn_end",
                count=len(post_msgs),
                previews=[(m.content or "")[:200] for m in post_msgs],
                roles=[m.role for m in post_msgs],
                contents=[m.content or "" for m in post_msgs],   # #734 全文
                messages=[msg_to_jsonable(m) for m in post_msgs],
            )

        # A deterministic owner hook may discover that continuing cannot change
        # the outcome. Close only after every tool-result message is appended,
        # preserving protocol validity and normal on_end/QC behavior. This is
        # not external cancellation: absent required outputs become incomplete.
        final_result = _hook_terminal_result(harness, state, messages, turn, all_tool_calls)
        if final_result is not None:
            break

        # ── (5a) 进展熔断（2026-08-13）────────────────────────────────────
        # 放在**工具执行完、checkpoint 之前**：此刻这一轮的持久后果已经落地，
        # "有没有发生什么"才问得出真答案。
        #
        # 它补的是另外三道的共同盲区 —— 协议熔断盯 tool-call 崩坏、重复调用
        # 缓存盯"同工具同参数"且靠白名单、空轮盯"无调用无正文"。v26 那条
        # 1482 轮从三道中间穿过去了：协议全程正常、每次 write_scratchpad 参数
        # 都不同、read_file 压根不在那张白名单里。信号改成"有没有变化"之后，
        # 白名单漏项这类缺陷在结构上不存在。
        calculation = completed_calculation(state, batch_calls, messages)
        # A repeat of an authenticated calculation is handled below, where
        # the author can resume from its console receipt instead of re-running it.
        unchanged_reads = read_progress.unchanged_batch(
            state, ctx.tool_call_records, delivered=delivered,
            workspace_changed=state.hook_state.get(FINGERPRINT_KEY) != workspace_before_tools,
        ) if calculation is None else 0
        reviewed = None
        # Give the executor the existing local recovery notice first. Escalate if
        # the same acknowledged material still blocks progress after that notice.
        if unchanged_reads and any(m.context_slot == "read_progress" for m in messages):
            reviewed = await supervision.review_coverage(state, ctx.tool_call_records)
            if final_result := apply_direction(turn):
                break
        if not reviewed and unchanged_reads >= read_progress.MAX_UNCHANGED_BATCHES:
            state.append_transcript("read_progress_exhausted", turn=turn,
                                    unchanged_batches=unchanged_reads)
            final_result = LoopResult(
                max_turns=_max_turns, turns=turn, tool_calls=all_tool_calls, messages=messages,
                final_text="重复读取未取得新的证据。已保存现有结果，未完成的部分需要新的证据或更窄的任务范围。",
                status="failed", terminal_cause="read_progress_exhausted",
            )
            break
        progress_view = [message for message in messages if message.context_slot != "read_progress"]
        if unchanged_reads:
            notice = framework_notice(
                "这些读取没有增加证据。用已有引用继续下一页、改变查证范围，"
                "或根据已收到的材料完成交付并说明缺口。"
            )
            notice.context_slot = "read_progress"
            progress_view.append(notice)
            state.append_transcript("read_progress_unchanged", turn=turn,
                                    unchanged_batches=unchanged_reads)
        render_context_change(state, messages, progress_view, turn=turn, source="read_progress")
        action = progress_response_signature(response.content, batch_calls)
        if calculation:
            # Repetitions and seeded controls may deliberately have the same code.
            # Different observed results constitute different scientific observations.
            action += ":" + calculation["console_sha256"]
        _progress = progress.record(state, action, turn=turn, records=ctx.tool_call_records)
        if harness.node_type == "_orchestrator" and research_progress.note_batch(
                state, ctx.tool_call_records, calculation=calculation):
            _persist_messages_checkpoint(state, messages, turn=turn)
            final_result = LoopResult(
                max_turns=_max_turns, turns=turn, tool_calls=all_tool_calls, messages=messages,
                final_text="已保存执行记录。接下来独立检查现有材料，换一种方法验证关键结论。",
                status="incomplete", terminal_cause="research_unresolved")
            break
        # Rewording whiteboard entries counts as a durable change for
        # ordinary work. On its own it cannot monopolize an entire project.
        if harness.node_type != "_orchestrator" and research_isolation.active(state):
            idle = all(row["name"] == "write_scratchpad"
                       or research_progress.defer_poll(row["name"], row["args"])
                       or (isinstance(row["result"], dict)
                           and row["result"].get("status") in {"error", "deferred"})
                       for row in ctx.tool_call_records)
            child_idle_batches = child_idle_batches + 1 if idle else 0
        if child_idle_batches >= research_progress.BATCH_LIMIT:
            state.append_transcript("research_child_stalled", stalled_batches=child_idle_batches)
            _persist_messages_checkpoint(state, messages, turn=turn)
            final_result = LoopResult(
                max_turns=_max_turns, turns=turn, tool_calls=all_tool_calls, messages=messages,
                final_text="当前子问题持续无新进展。保留已有材料，交回调度器改用其他方法。",
                status="incomplete", terminal_cause="research_unresolved")
            break
        if _progress.should_abort:
            if calculation:
                state.hook_state["interrupted_calculation_receipt"] = calculation
            state.append_transcript(
                "progress_circuit_break", turn=turn, repeat_streak=_progress.repeat_streak,
                stall_streak=_progress.stall_streak, cycle_period=_progress.cycle_period,
                **({"completed_calculation": calculation} if calculation else {}))
            diagnosis = _progress.diagnosis
            if calculation:
                diagnosis += (f" The last successful console output belongs to run {state.run_id}, "
                              f"turn {turn}, result_ref {calculation['result_ref']}.")
            final_result = LoopResult(
                max_turns=_max_turns,
                final_text=diagnosis, turns=turn,
                tool_calls=all_tool_calls, messages=messages, status="failed",
                terminal_cause="progress_circuit_break",
            )
            break
        if _progress.stall_streak == 0:
            from core.context_lifecycle import _slot
            messages[:] = [m for m in messages if _slot(m) != "progress_warning"]
        first_duplicate = (calculation and progress.repeat_warn_at > 0 and _progress.stall_streak
                           and _progress.repeat_streak == 1)
        if _progress.should_warn or first_duplicate:
            repeated = calculation and _progress.repeat_streak > 0 and not _progress.cycle_period
            text = (calculation_reminder(calculation, reviewer=state.node_type == "_reviewer")
                    if repeated else _progress.diagnosis)
            _inject_notice(state, messages, turn=turn, source="progress_breaker_warn", text=text)
            state.append_transcript(
                "progress_warning", turn=turn,
                repeat_streak=_progress.repeat_streak,
                stall_streak=_progress.stall_streak, cycle_period=_progress.cycle_period,
            )

        # Commit the end-of-turn hook and progress state after tool settlement.
        try:
            _persist_messages_checkpoint(state, messages, turn=turn)
            job_wait.acknowledge(state)
        except Exception as e:
            log.debug("messages checkpoint failed at turn %d: %s", turn, e)

        # ── 转轮记录（issue #733 第一步）───────────────────────────────────
        # 「这一轮为什么没停」从此有一等字段。三条恢复型 continue 各自带
        # reason（truncation_recovery / finish_gate_blocked / void_turn_rolled_back），
        # 这里是唯一的正常路径。测试从此能断言「恢复路径触发过」，而不是靠
        # 翻消息正文猜 —— [[右判决错路径]] 的机械解。
        state.append_transcript(
            "turn_transition", turn=turn, reason="tool_calls_executed",
            n_tool_calls=len(batch_calls or []))
        if editor.get("checking_sources") and not unresolved_tool_calls(messages):
            submitted = next((row for row in reversed(ctx.tool_call_records)
                              if _work_yield_matches(row, ("publish_reader_copy",), "")), None)
            if submitted:
                from shared.tools.document_sources import current_reader_document
                if current_reader_document(state):
                    final_result = LoopResult(turns=turn, max_turns=_max_turns, messages=messages,
                        tool_calls=all_tool_calls, final_text=submitted["args"]["content"],
                        status="completed", terminal_cause="hook_terminal_completed")
                    break
        if yield_after_tools and any(_work_yield_matches(row, yield_after_tools, yield_result_flag) for row in ctx.tool_call_records):
            from core.conversation_store import unresolved_tool_calls, tool_result_is_unconfirmed
            from core import cancellation
            cancellation.check("agent_loop.node_work_yield")
            if (not unresolved_tool_calls(messages)
                    and not any(tool_result_is_unconfirmed(row.get("result")) for row in ctx.tool_call_records)):
                # All actual effects/results in this provider batch are saved.
                # This yields runtime ownership, not a final answer, approval,
                # human pause or invented assistant/tool exchange.
                _persist_messages_checkpoint(state, messages, turn=turn)
                state.append_transcript("node_work_yield", turn=turn,
                    tools=[row["name"] for row in ctx.tool_call_records if row["name"] in yield_after_tools],
                    source="explicit_runtime_segment", provider_batch_acknowledged=True)
                final_result = LoopResult(final_text="", turns=turn, max_turns=_max_turns,
                    tool_calls=all_tool_calls, messages=messages, status="suspended", terminal_cause="node_work_yield")
                break

    # 触碰到 max_turns（无限制模式不会触发；除非 LLM / API 真的卡死）
    if final_result is None:
        log.warning("agent loop 在 max_turns=%d 时仍未拿到最终回答。", _max_turns)
        # 收尾宽限调用：轮次用尽 ≠ 没东西可交。已经跑完的模拟、已经写好的产物
        # 都是真产出，但旧行为直接把 final_text 写成一句诊断文案 —— 下游拿到的
        # 是"(达到 max_turns 但仍无最终回答)"，等于这一趟白跑。
        #
        # 再给一次**不带工具**的调用，让它把"做到哪了、产物在哪、还差什么"说清楚。
        # 不带工具是关键：带着工具它会继续干活，那就不是收尾而是偷加一轮。
        grace_text = await _grace_wrapup(
            llm=llm, messages=messages, state=state, turn=_max_turns,
        )
        final_result = LoopResult(
            max_turns=_max_turns,
            final_text=grace_text or "(达到 max_turns 但仍无最终回答)",
            turns=_max_turns,
            tool_calls=all_tool_calls,
            messages=messages,
            terminal_cause="turn_cap",
        )

    # ── (6) on_end hooks ─────────────────────────────────────────
    end_ctx = loop_hooks.HookContext(
        harness=harness, state=state, messages=messages, turn=final_result.turns,
    )
    from core.completion import configured
    if harness.node_type == "_orchestrator":
        from core.coordinator_turn import record
        record(state, final_result)
    if not configured(harness):
        await loop_hooks.run_on_end(hooks, end_ctx, final_result)

    return final_result


def _tc_brief(tc: dict) -> dict:
    return {
        "name": tc.get("function", {}).get("name"),
        "args_preview": (tc.get("function", {}).get("arguments") or "")[:200],
    }


# ── v0.7: messages checkpoint —— kill 后 resume 用 ────────────────────────

def _checkpoint_path(state):
    """每个 run 的 messages 持久化文件位置。

    2026-08-04：改为委托 conversation_store，**不要**在这里再写一遍路径。
    这份 checkpoint 的读者不止 agent_loop 自己 —— chat.py 的续连也要读它
    （e2e8 事故：第一轮 REPL 没跑完就重启，编排历史全丢，而这份 checkpoint
    就躺在旁边没人读）。路径各写一份 = 迟早对不上。
    """
    from core.conversation_store import checkpoint_path
    return checkpoint_path(state)


def _persist_messages_checkpoint(state, messages: list[LLMMessage],
                                   *, turn: int) -> None:
    """Atomically publish messages, dispatch anchors and their recovery state."""
    path = _checkpoint_path(state)
    from core.conversation_store import state_snapshot, tool_call_state, write_snapshot
    payload = {
        **state_snapshot(state),
        "turn": turn,
        "tool_dispatch": state.hook_state.get("_current_tool_call_id_being_executed"),
        "written_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "messages": [msg_to_jsonable(m) for m in messages],
    }
    pending, paused_calls = tool_call_state(messages)
    from core.research_isolation import held_names
    pending.update(held_names(state))
    anchors = {key: at for key, at in getattr(state, "_tool_dispatches", {}).items() if key in pending}
    if payload["tool_dispatch"] in pending:
        anchors.setdefault(payload["tool_dispatch"], payload["written_at"])
    # An approval may return an unknown effect. Keep the original dispatch
    # anchor through the pause so its owner can look up that exact request.
    if paused_calls:
        anchors.update({key: at for key, at in getattr(state, "_tool_dispatches", {}).items()
                        if key in paused_calls})
    payload["tool_dispatches"] = anchors
    payload["child_dispatches"] = {
        key: record for key, record in getattr(state, "_child_dispatches", {}).items()
        if record.get("call_id") == payload["tool_dispatch"] or record.get("background")
        or record.get("call_id") in paused_calls or record.get("call_id") in pending
    }
    # A completed request boundary is stronger than the absence of dispatch
    # timestamps. An unconfirmed tool may have no surviving timestamp.
    if not pending and not state.hook_state.get("_unconfirmed_tool_calls") and state.parent_dispatch_id:
        payload["settled_parent_dispatch_id"] = state.parent_dispatch_id
    write_snapshot(path, payload)
    state._child_dispatches = payload["child_dispatches"]
    state._tool_dispatches = anchors


def load_messages_checkpoint(state) -> tuple[list[LLMMessage], int] | None:
    """driver 在 resume 时调：读上次的 messages + 上次跑到第几 turn。

    返 (messages, last_turn) 或 None（checkpoint 不存在）。
    """
    path = _checkpoint_path(state)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        log.warning("messages checkpoint 读取失败：%s", e)
        return None
    from core.conversation_store import restore_snapshot
    restore_snapshot(state, data)
    msgs = restore_messages(
        state, data.get("messages") or [],
        through=data.get("written_at"))
    return msgs, int(data.get("turn") or 0)


_GRACE_PROMPT = (
    "轮次预算已用尽，这是最后一次发言，**不要再调用任何工具**。\n"
    "用几句话交代清楚三件事，供接手的人/节点直接使用：\n"
    "1. 已经做完并且落盘的是什么（给产物路径或标识）；\n"
    "2. 做到哪一步被打断的；\n"
    "3. 接着做要从哪里续上 —— 具体到下一步动作，别写「继续完成剩余工作」这种空话。\n"
    "不要道歉、不要复述任务背景。"
)


async def _grace_wrapup(*, llm, messages: list[LLMMessage], state, turn: int) -> str:
    """轮次用尽后的收尾宽限调用 —— 不带工具，只要一段交接说明。

    为什么值得多花这一次调用：轮次用尽不是失败，已经跑完的模拟和写好的产物都是
    真产出；但如果 final_text 只是一句"(达到 max_turns)"，下游就看不见这些东西，
    等于整趟白跑（E2E v23 实测：experiment 撞 40 轮被切断，14 个模拟全跑完，
    决策层却在 retry_reviewer / retry_curator 之间空转三小时）。

    **不给工具**是这次调用的要点：带着工具它会接着干活，那是偷加一轮，不是收尾。
    任何异常都吞掉回退到旧文案 —— 收尾是锦上添花，不能让它把 run 弄挂。
    """
    try:
        wrap_msgs = list(messages) + [
            LLMMessage(role="user", content=_GRACE_PROMPT)
        ]
        resp = await llm.chat(wrap_msgs, tools=None)
        text = (getattr(resp, "content", "") or "").strip()
        if not text:
            return ""
        try:
            state.append_transcript(
                "grace_wrapup", turn=turn, chars=len(text),
            )
        except Exception:
            pass
        return text
    except Exception as e:                      # noqa: BLE001
        log.warning("收尾宽限调用失败（回退到诊断文案）：%s", e)
        return ""


#: 截断也必须留下的 envelope 字段 —— 下游（平台 ingest / 事后审计）就靠它们
#: 判断这次调用是成是败、是谁的锅、**下一步该谁做**。
#:
#: `recovery` 是 2026-09-09 补的。工具早就可以写这一句、界面早就在读这一句
#: （`payload-view.ts` 的 `error.recovery`），中间没有任何一层把它传下去 ——
#: 读端有、写端零，于是界面永远退回按工具类型猜的兜底文案。编译失败那次的
#: "Review the document source" 就是这么来的：稿子没问题，缺的是 latexmk。
_ENVELOPE_KEYS = ("status", "error_code", "error", "recovery")


def _execution_facts(tool_name: str, result: Any) -> dict:
    """Preserve command and publication outcomes even when the preview is clipped."""
    if tool_name not in {"run_bash", "execute_python"} or not isinstance(result, dict):
        return {}
    facts = {}
    boundary = result.get("shell_boundary")
    if isinstance(boundary, dict):
        facts["shell_boundary"] = {key: boundary[key] for key in (
            "target", "backend", "network_access", "net_scope", "write_boundary_scope",
            "host_network_inferred", "restricted_read_mechanism", "run_local_packages",
        ) if key in boundary}
    if result.get("resource") in ("walltime", "memory", "pids", "storage", "output", "cpu"):
        facts["resource"] = result["resource"]
    if result.get("publication_status"):
        receipt = {key: result[key] for key in (
            "publication_status", "workspace_revision", "mode", "published", "unchanged",
            "changed_inputs", "changed_outputs",
        ) if key in result}
        if isinstance(result.get("candidates"), dict):
            receipt["candidates"] = list(result["candidates"])  # values are private host paths
        facts["workspace_receipt"] = receipt
    return facts


def _brief(result: Any) -> Any:
    """把过大的 tool 结果截断，方便看 transcript。

    ⚠️ **截 body，永远不截 envelope。**

    上一版超过 500 字节就把整个 dict `json.dumps` 成一个截断**字符串**，于是
    `{"status": "error", ...}` 变成 `'{"status": "error", "error": "…[truncated]'`。
    平台 ingest 判错的写法是 `isinstance(result, dict) and result["status"]`——
    字符串一律判不出错，这些失败全部落成 `tool.completed`，在界面上显示为
    **成功**。本机库里查到 659 条（占真实失败的 39%）。

    出错的结果尤其不能这样丢：错误正文是模型自纠和人排查的唯一依据。
    """
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) <= 500:
        return result
    # ⚠️ 只对**失败**改写形状。成功结果照旧压成截断字符串 —— 已经有消费方
    # 依赖这一点：experiment 的 contract_audit 拿"只剩截断字符串"当"不算成功"
    # 的保守判据，hypothesis 的 artifact_recovery 直接在字符串里找 `"passed"`。
    # 把成功结果也换成 envelope dict 会静默放宽一道审计、并弄丢 `passed`。
    if not isinstance(result, dict) or result.get("status") not in ("error", "failed"):
        return text[:500] + "...[truncated]"
    kept = {k: result[k] for k in _ENVELOPE_KEYS if k in result}
    rest = {k: v for k, v in result.items() if k not in kept}
    budget = max(200, 500 - len(json.dumps(kept, ensure_ascii=False, default=str)))
    if isinstance(kept.get("error"), str) and len(kept["error"]) > 1200:
        kept["error"] = kept["error"][:1200] + "…[truncated]"
    kept["_body_truncated"] = json.dumps(
        rest, ensure_ascii=False, default=str)[:budget] + "...[truncated]"
    return kept


# ── Resume API ──────────────────────────────────────────────────────────────

def write_pause_pending(state: State, pause_event: PauseEvent, turn: int) -> None:
    """落 pause_pending.json —— 进程崩溃后还能列出悬空 pause 的磁盘标记。

    写点只此一处：首次 pause（run_loop 内）与派发失败后的重新挂起
    （`reinstate_pause`）写的是同一份文件。
    """
    try:
        (state.root / "pause_pending.json").write_text(
            json.dumps({
                "run_id": state.run_id,
                "node_type": state.node_type,
                "question": pause_event.question,
                "options": pause_event.options,
                "asking_node_type": pause_event.asking_node_type,
                "pending_tool_call_id": pause_event.pending_tool_call_id,
                "paused_at_turn": turn,
                "paused_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            }, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        log.debug("pause_pending.json 写入失败：%s", e)


def end_pause(ctx: PausedRunContext, *, response_preview: str,
              recorded_decision: str | None = None, **fields: Any) -> None:
    """pause 的终点 —— **答复被受理的那一刻**，不是 LLM 续跑的那一刻。

    三件事一起做、只做一次：transcript 写 `loop_resume`、注册表清掉、磁盘
    标记删掉。三件事此前都在 `resume_loop` 里，而 decision package 的答复
    受理之后、`resume_loop` 之前，运行时还要先把人授权的 REVISE / REDIRECT
    目标节点整个跑完（`pause_driver._execute_authorized_action`，几十分钟到
    几小时）。这段时间里：

      · 注册表里 pause 还在、pause_pending.json 还在；
      · transcript 里最后一条状态事件是 `loop_pause`，平台据此把 run 投成
        waiting_human，界面一直画着「等你回答」的卡片；
      · 而人的答复（或连续档替人做的选择）早已被受理并正在执行。

    2026-10-28 实测（qinp，0.5.7 Windows，连续档）：卡片从 15:22 挂到 writing
    重跑结束，用户连打三句「继续」「你让我回答什么呢」都只能进收件箱。
    同一个洞在级联路径上修过一次（#1083，`drive_pause_chain` 给父 run 补写
    `loop_resume`），顶层路径一直没补 —— 因为"pause 什么时候结束"没有一个
    地方说了算。现在这里说了算。

    `resume_recorded` 置位后再调是空操作，所以 `resume_loop` 照旧调它：
    不经过受理路径的 pause（request_human_input / highrisk_confirm …）仍由
    `resume_loop` 在这一处记账，两条路写的是同一个事件。
    """
    if ctx.resume_recorded:
        return
    ctx.resume_recorded = True
    ctx.state.append_transcript(
        "loop_resume", pending_tool_call_id=ctx.pending_tool_call_id,
        response_preview=str(response_preview or "")[:200],
        recorded_decision=recorded_decision,      # #183 审计：权威动作是否已回填
        **fields,
    )
    clear_pause(ctx.run_id)
    try:
        (ctx.state.root / "pause_pending.json").unlink(missing_ok=True)
    except Exception:
        pass


def reinstate_pause(ctx: PausedRunContext, pause_event: PauseEvent, *, reason: str) -> None:
    """答复受理后运行时没能执行它 → 这个 run **重新**停下来等人。

    对所有投影来说这是一次新的 pause：注册表重新登记、磁盘标记重写、
    transcript 再写一条 `loop_pause`（平台据此再投成 waiting_human）。
    `pause_event` 带着失败原因，是接下来呈给人的那一张。
    """
    ctx.pause_event = pause_event
    ctx.pending_tool_call_id = pause_event.pending_tool_call_id or ctx.pending_tool_call_id
    ctx.resume_recorded = False
    register_pause(ctx)
    ctx.state.append_transcript(
        "loop_pause", turn=getattr(ctx.state, "turn", None),
        question=pause_event.question[:200],
        pending_tool_call_id=ctx.pending_tool_call_id,
        reinstated=True, reason=reason,
    )
    write_pause_pending(ctx.state, pause_event, getattr(ctx.state, "turn", 0) or 0)


def _hook_terminal_result(harness, state, messages, turn, tool_calls):
    terminal = state.hook_state.pop("_loop_terminal", None)
    if not isinstance(terminal, dict):
        return None
    status = str(terminal.get("status") or "completed")
    if status not in {"completed", "failed"}:
        status = "completed"
    state.append_transcript("loop_terminal_requested_by_hook", turn=turn,
                            requested_by=terminal.get("requested_by"), status=status,
                            reason=str(terminal.get("reason") or "")[:500])
    return LoopResult(max_turns=harness.max_turns,
                      final_text=str(terminal.get("final_text") or "The node reached a deterministic terminal condition."),
                      turns=turn, tool_calls=tool_calls, messages=messages, status=status,
                      terminal_cause=f"hook_terminal_{status}")


async def _finish_approved_tool_turn(harness, state, messages, call, result, *, turn, execution_id):
    """Finish the suspended tool turn through the same owner hooks as a new call."""
    arguments = parse_tool_arguments(call["function"].get("arguments"))
    row = {"name": call["function"]["name"], "args": arguments, "result": result,
           "execution_id": f"approval:{execution_id}"}
    context = loop_hooks.HookContext(harness=harness, state=state, messages=messages,
                                    turn=turn, tool_call_records=[row])
    post = await loop_hooks.run_on_turn_end(
        loop_hooks.list_hooks(resolve_enabled_hook_names(harness)), context)
    messages.extend(post)
    if post:
        state.append_transcript("hook_injection", turn=turn, phase="on_turn_end",
                                messages=[msg_to_jsonable(message) for message in post],
                                approval_resumed=True)


def _repeated_blocker(ctx: PausedRunContext, *, yield_unanswered: bool = False) -> LoopResult | None:
    """Give an alternative a chance, but never re-ask the same unavailable person forever."""
    from hashlib import sha256

    from core.secrets import redact

    event = ctx.pause_event
    meta = event.metadata or {}
    # Re-presenting a question issues fresh tool, operation and offer ids.
    key = [meta.get("type"), event.question, meta.get("category"), meta.get("host"),
           meta.get("authorization_key"), meta.get("producing_run_id")]
    fingerprint = sha256(json.dumps(key, default=str).encode()).hexdigest()
    seen = ctx.state.hook_state.setdefault("_unattended_blockers", [])
    if fingerprint not in seen and not yield_unanswered:
        seen.append(fingerprint)
        return None

    question = redact(event.question or "")[:240]
    reason = (f"连续请求决策，当前事项「{question}」未获答复或授权。保留原约束，改做独立检验。"
              if yield_unanswered else
              f"无人值守时再次遇到同一项未获答复的请求「{question}」。已停止重试，相关工作尚未完成。")
    ctx.state.hook_state["_unattended_stop"] = reason
    ctx.state.append_transcript("unattended_blocker", question=question, offer_id=event.offer_id)
    result = LoopResult(
        final_text=reason, turns=0, max_turns=ctx.harness.max_turns,
        messages=ctx.messages, status="incomplete", terminal_cause="unattended_blocker",
    )
    # This boundary bypasses run_loop; a sequence of unanswered offers must
    # still advance the same no-progress counter as any other stalled turn.
    from core import continuous_research
    if ctx.state.node_type == "_orchestrator" and continuous_research.enabled(ctx.state):
        from core.coordinator_turn import record
        record(ctx.state, result)
        continuous_research.note_turn(ctx.state, result)
    return result


async def resume_loop(ctx: PausedRunContext, response_text: str,
                      *, recorded_decision: str | None = None, yield_unanswered: bool = False) -> LoopResult:
    """用 user 回答 resume 一个 paused 节点 run。

    流程：
      1. 在 messages 里找到 pending_tool_call_id 对应那条 tool_result 消息
         把它的 content 从 pause placeholder 替换成 user 回答
      2. 写一条 transcript 记录
      3. 调 run_loop 继续

    recorded_decision（#183）：decision package 的答复已被 `record_decision_answer`
    机械解析成权威动作时，把它的人类可读渲染一并回填。只回原始文本（常是裸
    数字 "1"）会让 LLM 按最常见选项集重新解读 —— 实测 review-failed 专用集里
    [1]=RETRY REVIEWER 被复述成 "PROCEED"，据此标 task complete 并对人谎报
    review 已放行。权威动作进 payload 后，复述不可能再与账本分叉。

    如果 resume 之后又 pause 了，会返回新的 paused LoopResult（chat.py 再 resume）。

    注意：resume 用的 messages 是 paused 时保留的那个列表（mutable）。我们替换
    tool_result 后，run_loop 内不会重新写这条（它检查 messages[-1].role != 'tool'
    才进下一轮 LLM），所以 LLM 下一轮会自然看到完整的工具结果序列。
    """
    from core.node_continuation import continue_node, resume_parent_answer
    from core.pause_driver import AutomaticAnswer, Unanswered, unattended
    if (ctx.pause_event.metadata or {}).get("runtime_phase_parent"):
        return await resume_parent_answer(ctx, response_text)
    from core import approvals
    if (ctx.pause_event.metadata or {}).get("type") in approvals.PERMISSION_TYPES:
        from core import research_isolation
        from core.conversation_store import UnconfirmedToolOutcome, tool_result_is_unconfirmed
        try:
            result = await approvals.resume(ctx, response_text)
        except UnconfirmedToolOutcome:
            if not research_isolation.active(ctx.state):
                raise
            result = dict(status="unknown", outcome="unknown", do_not_resubmit=True, safe_to_retry=False)
        name = None
        for index in range(len(ctx.messages) - 1, -1, -1):
            message = ctx.messages[index]
            if message.role == "tool" and message.tool_call_id == ctx.pending_tool_call_id:
                name = message.name
                ctx.messages[index] = LLMMessage(role="tool", name=name,
                    tool_call_id=ctx.pending_tool_call_id, content=json.dumps(result, ensure_ascii=False))
                break
        else:
            raise approvals.ApprovalError("Original approval tool receipt is missing")
        ctx.state.append_transcript("tool_result", turn=ctx.state.hook_state.get("_current_turn", 0),
            name=name, tool_call_id=ctx.pending_tool_call_id, content=json.dumps(result, ensure_ascii=False),
            approval_resumed=True)
        if result.get("status") != "pause":
            call = next(c for m in reversed(ctx.messages) for c in m.tool_calls or []
                        if c.get("id") == ctx.pending_tool_call_id)
            if research_isolation.active(ctx.state) and tool_result_is_unconfirmed(result):
                research_isolation.remember(ctx.state, call)
            await _finish_approved_tool_turn(ctx.harness, ctx.state, ctx.messages, call, result,
                turn=ctx.state.hook_state.get("_current_turn", 0),
                execution_id=ctx.pause_event.metadata["approval_operation_id"])
        _persist_messages_checkpoint(ctx.state, ctx.messages,
                                     turn=ctx.state.hook_state.get("_current_turn", 0))
        if result.get("status") == "pause":
            end_pause(ctx, response_preview="Operation approval expired; renewed")
            call = next(c for m in reversed(ctx.messages) for c in m.tool_calls or []
                        if c.get("id") == ctx.pending_tool_call_id)
            return _pause_loop(ctx.harness, ctx.state, ctx.messages, ctx.llm, call, result,
                turn=1, all_tool_calls=[], max_turns=ctx.harness.max_turns)
        end_pause(ctx, response_preview="Operation approval accepted")
        if unattended() and isinstance(response_text, AutomaticAnswer) and response_text == "deny":
            if stopped := _repeated_blocker(ctx, yield_unanswered=yield_unanswered):
                return stopped
        return await continue_node(ctx.harness, ctx.state, ctx.messages, ctx.llm)

    # 1. 找到 pending tool_result 并替换 content
    target_id = ctx.pending_tool_call_id
    answered_by = "auto" if isinstance(response_text, AutomaticAnswer) else "person"
    found = False
    for i in range(len(ctx.messages) - 1, -1, -1):
        m = ctx.messages[i]
        if m.role == "tool" and m.tool_call_id == target_id:
            new_payload = {
                "status": "success",
                "response": response_text,
                "asked_by": ctx.pause_event.asking_node_type,
                "answered_by": answered_by,
                "automatic": answered_by == "auto",
            }
            if isinstance(response_text, Unanswered):
                new_payload.update(status="blocked", error_code="human_input_unavailable",
                                   answered_by="nobody", authorized=False)
            elif answered_by == "auto":
                new_payload["answer_source_note"] = (
                    "运行时自动选择。不能表述为用户确认或扩大用户授权。"
                )
            if recorded_decision:
                # 权威字段放在 response 之后，且措辞明确压过原始文本的歧义。
                new_payload["recorded_decision"] = recorded_decision
                source = "自动" if answered_by == "auto" else "人工"
                new_payload["authoritative"] = (
                    f"框架已记录{source}选择：{recorded_decision}。"
                    "这是权威结果 —— 不要再自行解读上面的 response 原文，"
                    "更不要把它当成别的选项（不同 package 的选项集不同，"
                    "裸数字在不同集里含义不同）。请严格按此动作执行。"
                )
            ctx.messages[i] = LLMMessage(
                role="tool",
                tool_call_id=target_id,
                name=m.name,
                content=json.dumps(new_payload, ensure_ascii=False),
                origin="caller" if answered_by == "person" else "tool",
            )
            found = True
            break

    if not found:
        log.warning("resume_loop: 找不到 tool_call_id=%r 的 pending 消息", target_id)
        # `_max_turns` 是 run_loop 里的局部名，这里从来没有它 —— 这条失败路径自 08-13 起
        # 一走就是 NameError，「resume 失败」被一个崩溃盖住（#1254 测试里撞出来的）。
        return LoopResult(
            max_turns=ctx.harness.max_turns,
            final_text="(resume 失败：找不到 pending tool_call)",
            turns=0,
            messages=ctx.messages,
            status="failed",
        )

    # 2. pause 的终点记账（已在答复受理时记过的，这里是空操作）
    end_pause(ctx, response_preview=response_text, recorded_decision=recorded_decision)
    if isinstance(response_text, Unanswered):
        if stopped := _repeated_blocker(ctx, yield_unanswered=yield_unanswered):
            return stopped

    # An alternative may finish the assignment. An open formal decision tied
    # to this exact package still prevents declaring the assignment complete.
    result = await continue_node(ctx.harness, ctx.state, ctx.messages, ctx.llm)
    meta = ctx.pause_event.metadata or {}
    if (isinstance(response_text, Unanswered) and meta.get("type") == "decision_package"
            and result.status == "completed" and meta.get("producing_run_id")):
        from core.closure import open_post_node_flows

        if any(entry.get("producing_run_id") == meta["producing_run_id"]
               and entry.get("decision_state") in {"awaiting_human", "awaiting_manual_edit"}
               for entry in open_post_node_flows(ctx.state)):
            reason = "仍有研究决策需要本人确认。已保留现有成果，停止无人值守续轮。"
            ctx.state.hook_state["_unattended_stop"] = reason
            ctx.state.append_transcript("unattended_blocker", offer_id=ctx.pause_event.offer_id,
                                        producing_run_id=meta["producing_run_id"])
            return replace(result, final_text=f"{result.final_text}\n\n{reason}".strip(),
                           status="incomplete", terminal_cause="unattended_blocker",
                           completion_admission=None)
    return result
